// MT5SocketClient v3.00 for LocalDex. Win64, DLL imports required.
// Outbound plain TCP. Every configured endpoint can issue trading commands.
// On connect: hello. Incoming NDJSON: id, account, action, params.
// PLACE_LADDER: symbol, type, orders:[{price,volume,...}]. Wire volume is lots.
// Optional child sl/tp. Progress frames precede the final per-child results.
// Writes require unique IDs. GET_REQUEST_STATUS takes params.request_id.
// Keep the terminal's MQL5/Files journal when restarting or updating.
#property copyright "LocalDex"
#property version "3.00"
#property strict

#include <Trade/Trade.mqh>

#import "ws2_32.dll"
int WSAStartup(ushort version, uchar &data[]);
int WSACleanup();
int WSAGetLastError();
ulong socket(int af,int type,int protocol);
int closesocket(ulong s);
int connect(ulong s,uchar &addr[],int len);
int WSAPoll(ulong &fds[],uint count,int timeout);
int getsockopt(ulong s,int level,int opt,int &value[],int &len);
int recv(ulong s,uchar &buf[],int len,int flags);
int send(ulong s,uchar &buf[],int len,int flags);
int ioctlsocket(ulong s,uint cmd,uint &arg);
#import

#define INVALID_SOCK 0xFFFFFFFFFFFFFFFF
#define FIONBIO_CMD 0x8004667E
#define WOULD_BLOCK 10035
#define MAX_FRAME 4194304
#define MAX_TOKENS 150000
#define MAX_DEPTH 16

input string ServerAddress="127.0.0.1";
input int ServerPort=5555;
input int ReconnectDelayMs=500;
input int TimerIntervalMs=10;
input int ClientIdleTimeoutMs=30000;
input ulong MagicNumber=5555;
input int DeviationPoints=10;

ulong client=INVALID_SOCK,last_io=0;
bool winsock=false;
uchar incoming[];
CTrade trade;
long active_account=0;

// Strict bounded JSON token parser. Each token points past its descendants.
struct JToken { int from; int to; int next; int kind; };
JToken jt[];
string js;
int jp=0, jn=0;
bool jbad=false;
enum JKind { J_OBJ=1,J_ARR,J_STR,J_NUM,J_TRUE,J_FALSE,J_NULL };

void WS()
{
   while(jp<StringLen(js))
   {
      ushort c=StringGetCharacter(js,jp);
      if(c!=32 && c!=9 && c!=10 && c!=13) break;
      jp++;
   }
}
bool Digit(ushort c) { return c>=48 && c<=57; }
int Hex(ushort c)
{
   if(c>=48 && c<=57) return (int)c-48;
   if(c>=65 && c<=70) return (int)c-55;
   if(c>=97 && c<=102) return (int)c-87;
   return -1;
}
bool ScanString()
{
   jp++;
   while(jp<StringLen(js))
   {
      ushort c=StringGetCharacter(js,jp++);
      if(c==34) return true;
      if(c<32) return false;
      if(c==92)
      {
         if(jp>=StringLen(js)) return false;
         c=StringGetCharacter(js,jp++);
         if(c==117)
         {
            if(jp+4>StringLen(js)) return false;
            for(int k=0;k<4;k++) if(Hex(StringGetCharacter(js,jp++))<0) return false;
         }
         else if(c!=34 && c!=92 && c!=47 && c!=98 && c!=102 && c!=110 && c!=114 && c!=116) return false;
      }
   }
   return false;
}
bool ScanNumber()
{
   int n=StringLen(js);
   if(jp<n && StringGetCharacter(js,jp)==45) jp++;
   if(jp>=n || !Digit(StringGetCharacter(js,jp))) return false;
   if(StringGetCharacter(js,jp)==48) jp++;
   else while(jp<n && Digit(StringGetCharacter(js,jp))) jp++;
   if(jp<n && StringGetCharacter(js,jp)==46)
   {
      jp++;
      if(jp>=n || !Digit(StringGetCharacter(js,jp))) return false;
      while(jp<n && Digit(StringGetCharacter(js,jp))) jp++;
   }
   if(jp<n && (StringGetCharacter(js,jp)==69 || StringGetCharacter(js,jp)==101))
   {
      jp++;
      if(jp<n && (StringGetCharacter(js,jp)==43 || StringGetCharacter(js,jp)==45)) jp++;
      if(jp>=n || !Digit(StringGetCharacter(js,jp))) return false;
      while(jp<n && Digit(StringGetCharacter(js,jp))) jp++;
   }
   return true;
}
bool ParseValue(int depth)
{
   WS();
   if(depth>MAX_DEPTH || jp>=StringLen(js) || jn>=MAX_TOKENS) return false;
   int t=jn++;
   if(ArrayResize(jt,jn,1024)!=jn) return false;
   jt[t].from=jp;
   ushort c=StringGetCharacter(js,jp);
   if(c==123 || c==91)
   {
      bool obj=(c==123);
      jt[t].kind=obj?J_OBJ:J_ARR;
      ushort end=obj?125:93;
      jp++; WS();
      if(jp<StringLen(js) && StringGetCharacter(js,jp)==end) jp++;
      else
      {
         while(true)
         {
            WS();
            if(obj)
            {
               if(jp>=StringLen(js) || StringGetCharacter(js,jp)!=34) return false;
               if(!ParseValue(depth+1)) return false;
               WS();
               if(jp>=StringLen(js) || StringGetCharacter(js,jp++)!=58) return false;
            }
            if(!ParseValue(depth+1)) return false;
            WS();
            if(jp>=StringLen(js)) return false;
            ushort sep=StringGetCharacter(js,jp++);
            if(sep==end) break;
            if(sep!=44) return false;
         }
      }
   }
   else if(c==34) { jt[t].kind=J_STR; if(!ScanString()) return false; }
   else if(c==45 || Digit(c)) { jt[t].kind=J_NUM; if(!ScanNumber()) return false; }
   else if(StringSubstr(js,jp,4)=="true") { jt[t].kind=J_TRUE; jp+=4; }
   else if(StringSubstr(js,jp,5)=="false") { jt[t].kind=J_FALSE; jp+=5; }
   else if(StringSubstr(js,jp,4)=="null") { jt[t].kind=J_NULL; jp+=4; }
   else return false;
   jt[t].to=jp; jt[t].next=jn;
   return true;
}
string Decode(int t)
{
   if(t<0 || t>=jn || jt[t].kind!=J_STR) return "";
   string out="";
   for(int i=jt[t].from+1;i<jt[t].to-1;i++)
   {
      ushort c=StringGetCharacter(js,i);
      if(c==92)
      {
         c=StringGetCharacter(js,++i);
         if(c==117)
         {
            int v=0;
            for(int k=0;k<4;k++) v=v*16+Hex(StringGetCharacter(js,++i));
            c=(ushort)v;
         }
         else if(c==98) c=8;
         else if(c==102) c=12;
         else if(c==110) c=10;
         else if(c==114) c=13;
         else if(c==116) c=9;
      }
      out+=ShortToString(c);
   }
   return out;
}
int Field(int t,string key)
{
   if(t<0 || t>=jn || jt[t].kind!=J_OBJ) return -1;
   int found=-1;
   for(int i=t+1;i<jt[t].next;i=jt[i+1].next)
   {
      if(Decode(i)==key)
      {
         if(found>=0) { jbad=true; return -1; }
         found=i+1;
      }
   }
   return found;
}
bool Parse(string line)
{
   js=line; jp=0; jn=0; jbad=false; ArrayResize(jt,0);
   if(!ParseValue(0)) return false;
   WS();
   if(jp!=StringLen(js) || jt[0].kind!=J_OBJ) return false;
   // Reject duplicate object keys before interpreting any write.
   for(int t=0;t<jn;t++)
   {
      if(jt[t].kind!=J_OBJ) continue;
      int fields=0;
      for(int i=t+1;i<jt[t].next;i=jt[i+1].next)
         if(++fields>32 || jt[i].to-jt[i].from>128) return false;
      for(int i=t+1;i<jt[t].next;i=jt[i+1].next)
         if(Field(t,Decode(i))<0) return false;
   }
   return !jbad;
}
string Str(int t,string key) { return Decode(Field(t,key)); }
bool NumberToken(int i,double &v)
{
   if(i<0 || i>=jn || jt[i].kind!=J_NUM) return false;
   v=StringToDouble(StringSubstr(js,jt[i].from,jt[i].to-jt[i].from));
   return MathIsValidNumber(v);
}
bool Num(int t,string key,double &v) { return NumberToken(Field(t,key),v); }
bool OptNum(int t,string key,double &v)
{
   int i=Field(t,key);
   return i<0 || NumberToken(i,v);
}
bool UIntToken(int i,ulong &v)
{
   if(i<0 || i>=jn || (jt[i].kind!=J_STR && jt[i].kind!=J_NUM)) return false;
   string s=jt[i].kind==J_STR?Decode(i):StringSubstr(js,jt[i].from,jt[i].to-jt[i].from);
   if(StringLen(s)==0 || StringLen(s)>20) return false;
   v=0;
   for(int k=0;k<StringLen(s);k++)
   {
      ushort c=StringGetCharacter(s,k);
      if(!Digit(c)) return false;
      ulong d=(ulong)(c-48);
      if(v>(ULONG_MAX-d)/10) return false;
      v=v*10+d;
   }
   return v>0;
}
string Q(string s)
{
   string out="\"";
   for(int i=0;i<StringLen(s);i++)
   {
      ushort c=StringGetCharacter(s,i);
      if(c==34 || c==92) out+="\\"+ShortToString(c);
      else if(c<32) out+=StringFormat("\\u%04x",(uint)c);
      else out+=ShortToString(c);
   }
   return out+"\"";
}
string N(double v) { return MathIsValidNumber(v)?DoubleToString(v,15):"null"; }
string PriceN(string symbol,double v)
{
   int digits=(int)SymbolInfoInteger(symbol,SYMBOL_DIGITS);
   if(digits<0 || digits>16) return N(v);
   return MathIsValidNumber(v)?DoubleToString(v,digits):"null";
}
string U(ulong v) { return Q(StringFormat("%I64u",v)); }
string B(bool v) { return v?"true":"false"; }
string Reply(string id,bool ok,int code,string message,string data)
{
   return "{\"id\":"+Q(id)+",\"account\":"+U((ulong)AccountInfoInteger(ACCOUNT_LOGIN))+
          ",\"success\":"+B(ok)+",\"error_code\":"+IntegerToString(code)+
          ",\"error_message\":"+Q(message)+",\"data\":"+data+"}";
}
bool SameAccount() { return active_account>0 && AccountInfoInteger(ACCOUNT_LOGIN)==active_account && AccountInfoString(ACCOUNT_SERVER)==session_server; }
bool SafeId(string id)
{
   int n=StringLen(id);
   if(n<1 || n>64) return false;
   for(int i=0;i<n;i++)
   {
      ushort c=StringGetCharacter(id,i);
      if(!Digit(c) && !(c>=65 && c<=90) && !(c>=97 && c<=122) && c!=45 && c!=95) return false;
   }
   return true;
}

// One outbound session. Linux owns the operation lifetime and closes after the result.
// Connect attempts rotate across IPv4 addresses. No quotes are needed for timing.
string hosts[];
int next_host=0;
ulong next_try=0, started=0;
bool connecting=false;
long session_login=0;
string session_server="";
bool IPv4(string ip,uchar &addr[])
{
   string parts[];
   if(StringSplit(ip,'.',parts)!=4) return false;
   for(int k=0;k<4;k++)
   {
      int n=StringLen(parts[k]);
      if(n<1 || n>3) return false;
      for(int j=0;j<n;j++) if(!Digit(StringGetCharacter(parts[k],j))) return false;
      long v=StringToInteger(parts[k]);
      if(v<0 || v>255) return false;
      addr[k+4]=(uchar)v;
   }
   return addr[4]!=0 && addr[4]<224;
}
void Disconnect()
{
   if(client!=INVALID_SOCK) closesocket(client);
   client=INVALID_SOCK;
   connecting=false;
   session_login=0;
   session_server="";
   ArrayResize(incoming,0);
   next_try=GetTickCount64()+(ulong)ReconnectDelayMs;
}
int OnInit()
{
   if(ServerPort<1 || ServerPort>65535 || ReconnectDelayMs<1 || TimerIntervalMs<1 ||
      ClientIdleTimeoutMs<1000 || DeviationPoints<0) return INIT_PARAMETERS_INCORRECT;
   int count=StringSplit(ServerAddress,',',hosts);
   if(count<1) return INIT_PARAMETERS_INCORRECT;
   uchar addr[16];
   for(int i=0;i<count;i++)
   {
      StringTrimLeft(hosts[i]); StringTrimRight(hosts[i]);
      if(!IPv4(hosts[i],addr)) { Print("Invalid IPv4 address at list index ",i); return INIT_PARAMETERS_INCORRECT; }
   }
   uchar wd[512];
   if(WSAStartup(0x0202,wd)!=0) return INIT_FAILED;
   winsock=true;
   trade.SetAsyncMode(false);
   trade.SetExpertMagicNumber(MagicNumber);
   trade.SetDeviationInPoints((ulong)DeviationPoints);
   if(!EventSetMillisecondTimer(TimerIntervalMs)) return INIT_FAILED;
   Print("LocalDex MT5Client 3.00, endpoints=",count,", port=",ServerPort,", magic=",MagicNumber);
   return INIT_SUCCEEDED;
}
void OnDeinit(const int reason)
{
   EventKillTimer(); Disconnect();
   if(winsock) WSACleanup();
   winsock=false;
}
void Connected()
{
   connecting=false;
   session_login=AccountInfoInteger(ACCOUNT_LOGIN);
   session_server=AccountInfoString(ACCOUNT_SERVER);
   if(session_login<=0 || !TerminalInfoInteger(TERMINAL_CONNECTED)) { Disconnect(); return; }
   last_io=GetTickCount64();
   // Routing only. No account data or writes until a matching request arrives.
   SendFrame("{\"event\":\"hello\",\"version\":\"3.00\",\"account\":"+U((ulong)session_login)+
             ",\"server\":"+Q(session_server)+"}");
}
void BeginConnect()
{
   uchar addr[16]; ArrayInitialize(addr,0);
   addr[0]=2; addr[2]=(uchar)(ServerPort>>8); addr[3]=(uchar)(ServerPort&255);
   int index=next_host;
   next_host=(next_host+1)%ArraySize(hosts);
   if(!IPv4(hosts[index],addr)) { Disconnect(); return; }
   client=socket(2,1,6);
   uint one=1;
   if(client==INVALID_SOCK || ioctlsocket(client,FIONBIO_CMD,one)!=0) { Disconnect(); return; }
   started=GetTickCount64();
   int rc=connect(client,addr,16);
   if(rc==0) { Connected(); return; }
   int err=WSAGetLastError();
   if(err!=WOULD_BLOCK && err!=10036 && err!=10037) { Disconnect(); return; }
   connecting=true;
}
void PollConnect()
{
   if(GetTickCount64()-started>=1500) { Disconnect(); return; }
   // Win64 WSAPOLLFD: SOCKET (8), events (2), revents (2), padding (4).
   ulong fd[2]; fd[0]=client; fd[1]=0x0010; // POLLWRNORM
   int ready=WSAPoll(fd,1,0);
   if(ready==0) return;
   int events=(int)((fd[1]>>16)&65535);
   int error[1]; error[0]=0;
   int len=4;
   if(ready<0 || (events&0x0007)!=0 || (events&0x0010)==0 ||
      getsockopt(client,65535,0x1007,error,len)!=0 || error[0]!=0)
   { Disconnect(); return; }
   Connected();
}
bool SendFrame(string frame)
{
   if(client==INVALID_SOCK) return false;
   uchar bytes[],part[];
   int n=StringToCharArray(frame+"\n",bytes,0,WHOLE_ARRAY,CP_UTF8)-1;
   if(n<=0 || n>MAX_FRAME) { Disconnect(); return false; }
   int offset=0;
   ulong start=GetTickCount64();
   while(offset<n && !IsStopped())
   {
      int count=(int)MathMin(n-offset,16384);
      if(ArrayResize(part,count)!=count) break;
      ArrayCopy(part,bytes,0,offset,count);
      int sent=send(client,part,count,0);
      if(sent>0) { offset+=sent; last_io=GetTickCount64(); }
      else if(sent==0 || WSAGetLastError()!=WOULD_BLOCK) break;
      else Sleep(1);
      if(GetTickCount64()-start>5000) break;
   }
   if(offset!=n) { Disconnect(); return false; }
   return true;
}
void OnTimer()
{
   if(client==INVALID_SOCK)
   {
      if(GetTickCount64()>=next_try && TerminalInfoInteger(TERMINAL_CONNECTED) &&
         AccountInfoInteger(ACCOUNT_LOGIN)>0) BeginConnect();
      return;
   }
   if(connecting) { PollConnect(); return; }
   if(session_login!=AccountInfoInteger(ACCOUNT_LOGIN) || session_server!=AccountInfoString(ACCOUNT_SERVER) ||
      !TerminalInfoInteger(TERMINAL_CONNECTED) || GetTickCount64()-last_io>(ulong)ClientIdleTimeoutMs)
   { Disconnect(); return; }
   uchar buf[16384];
   int n=recv(client,buf,ArraySize(buf),0);
   if(n==0) { Disconnect(); return; }
   if(n<0)
   {
      if(WSAGetLastError()!=WOULD_BLOCK) Disconnect();
      return;
   }
   last_io=GetTickCount64();
   int old=ArraySize(incoming);
   if(old+n>MAX_FRAME || ArrayResize(incoming,old+n,16384)!=old+n) { Disconnect(); return; }
   ArrayCopy(incoming,buf,old,0,n);
   int begin=0;
   for(int i=old;i<ArraySize(incoming);i++)
   {
      if(incoming[i]==0) { Disconnect(); return; }
      if(incoming[i]!=10) continue;
      if(i==begin) { begin++; continue; }
      string line=CharArrayToString(incoming,begin,i-begin,CP_UTF8);
      begin=i+1;
      Dispatch(line);
      if(client==INVALID_SOCK) return;
   }
   if(begin>0)
   {
      int remaining=ArraySize(incoming)-begin;
      for(int i=0;i<remaining;i++) incoming[i]=incoming[begin+i];
      ArrayResize(incoming,remaining);
   }
}
void OnTick() {}

string AccountData()
{
   return "{\"login\":"+U((ulong)AccountInfoInteger(ACCOUNT_LOGIN))+
      ",\"currency\":"+Q(AccountInfoString(ACCOUNT_CURRENCY))+
      ",\"server\":"+Q(AccountInfoString(ACCOUNT_SERVER))+
      ",\"balance\":"+N(AccountInfoDouble(ACCOUNT_BALANCE))+
      ",\"equity\":"+N(AccountInfoDouble(ACCOUNT_EQUITY))+
      ",\"margin\":"+N(AccountInfoDouble(ACCOUNT_MARGIN))+
      ",\"free_margin\":"+N(AccountInfoDouble(ACCOUNT_MARGIN_FREE))+
      ",\"leverage\":"+IntegerToString(AccountInfoInteger(ACCOUNT_LEVERAGE))+
      ",\"limit_orders\":"+IntegerToString(AccountInfoInteger(ACCOUNT_LIMIT_ORDERS))+
      ",\"orders_total\":"+IntegerToString(OrdersTotal())+
      ",\"margin_mode\":"+IntegerToString(AccountInfoInteger(ACCOUNT_MARGIN_MODE))+
      ",\"trade_allowed\":"+B(AccountInfoInteger(ACCOUNT_TRADE_ALLOWED)!=0)+
      ",\"trade_expert\":"+B(AccountInfoInteger(ACCOUNT_TRADE_EXPERT)!=0)+
      ",\"terminal_trade_allowed\":"+B(TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)!=0)+
      ",\"fifo_close\":"+B(AccountInfoInteger(ACCOUNT_FIFO_CLOSE)!=0)+"}";
}
bool Quote(string symbol,MqlTick &tick)
{
   return symbol!="" && SymbolSelect(symbol,true) && SymbolInfoTick(symbol,tick)
       && MathIsValidNumber(tick.bid) && MathIsValidNumber(tick.ask) && tick.bid>0 && tick.ask>=tick.bid;
}
string TickData(string symbol,MqlTick &tick)
{
   return "{\"bid\":"+PriceN(symbol,tick.bid)+",\"ask\":"+PriceN(symbol,tick.ask)+",\"last\":"+PriceN(symbol,tick.last)+
          ",\"volume\":"+StringFormat("%I64u",tick.volume)+
          ",\"time\":"+Q(TimeToString(tick.time,TIME_DATE|TIME_SECONDS))+
          ",\"time_msc\":"+IntegerToString(tick.time_msc)+"}";
}
string SymbolData(string symbol)
{
   MqlTick tick;
   if(!Quote(symbol,tick)) return "";
   return "{\"symbol\":"+Q(symbol)+
      ",\"contract_size\":"+N(SymbolInfoDouble(symbol,SYMBOL_TRADE_CONTRACT_SIZE))+
      ",\"volume_min\":"+N(SymbolInfoDouble(symbol,SYMBOL_VOLUME_MIN))+
      ",\"volume_max\":"+N(SymbolInfoDouble(symbol,SYMBOL_VOLUME_MAX))+
      ",\"volume_step\":"+N(SymbolInfoDouble(symbol,SYMBOL_VOLUME_STEP))+
      ",\"volume_limit\":"+N(SymbolInfoDouble(symbol,SYMBOL_VOLUME_LIMIT))+
      ",\"digits\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_DIGITS))+
      ",\"point\":"+N(SymbolInfoDouble(symbol,SYMBOL_POINT))+
      ",\"tick_size\":"+N(SymbolInfoDouble(symbol,SYMBOL_TRADE_TICK_SIZE))+
      ",\"tick_value\":"+N(SymbolInfoDouble(symbol,SYMBOL_TRADE_TICK_VALUE))+
      ",\"stops_level\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_TRADE_STOPS_LEVEL))+
      ",\"freeze_level\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_TRADE_FREEZE_LEVEL))+
      ",\"trade_mode\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_TRADE_MODE))+
      ",\"order_mode\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_ORDER_MODE))+
      ",\"filling_mode\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_FILLING_MODE))+
      ",\"expiration_mode\":"+IntegerToString(SymbolInfoInteger(symbol,SYMBOL_EXPIRATION_MODE))+
      ",\"currency_base\":"+Q(SymbolInfoString(symbol,SYMBOL_CURRENCY_BASE))+
      ",\"currency_profit\":"+Q(SymbolInfoString(symbol,SYMBOL_CURRENCY_PROFIT))+
      ",\"currency_margin\":"+Q(SymbolInfoString(symbol,SYMBOL_CURRENCY_MARGIN))+
      ",\"bid\":"+PriceN(symbol,tick.bid)+",\"ask\":"+PriceN(symbol,tick.ask)+
      ",\"limit_orders\":"+IntegerToString(AccountInfoInteger(ACCOUNT_LIMIT_ORDERS))+
      ",\"orders_total\":"+IntegerToString(OrdersTotal())+"}";
}
string SymbolsData(int params)
{
   int flag=Field(params,"all");
   bool selected=!(flag>=0 && jt[flag].kind==J_TRUE);
   string result="{\"symbols\":[";
   int total=SymbolsTotal(selected);
   bool first=true;
   for(int i=0;i<total;i++)
   {
      string s=SymbolName(i,selected);
      if(s=="") continue;
      if(!first) result+=",";
      result+=Q(s); first=false;
   }
   return result+"]}";
}
string PositionsData()
{
   string result="{\"positions\":[";
   bool first=true;
   for(int i=0;i<PositionsTotal();i++)
   {
      ulong ticket=PositionGetTicket(i);
      if(ticket==0 || !PositionSelectByTicket(ticket)) return "";
      string symbol=PositionGetString(POSITION_SYMBOL);
      double contract=SymbolInfoDouble(symbol,SYMBOL_TRADE_CONTRACT_SIZE);
      if(contract<=0) return "";
      if(!first) result+=",";
      first=false;
      result+="{\"ticket\":"+U(ticket)+",\"symbol\":"+Q(symbol)+
       ",\"type\":"+Q(PositionGetInteger(POSITION_TYPE)==POSITION_TYPE_BUY?"BUY":"SELL")+
       ",\"volume\":"+N(PositionGetDouble(POSITION_VOLUME))+
       ",\"contract_size\":"+N(contract)+
       ",\"open_price\":"+PriceN(symbol,PositionGetDouble(POSITION_PRICE_OPEN))+
       ",\"profit\":"+N(PositionGetDouble(POSITION_PROFIT))+
       ",\"swap\":"+N(PositionGetDouble(POSITION_SWAP))+
       ",\"currency\":"+Q(AccountInfoString(ACCOUNT_CURRENCY))+
       ",\"sl\":"+PriceN(symbol,PositionGetDouble(POSITION_SL))+
       ",\"tp\":"+PriceN(symbol,PositionGetDouble(POSITION_TP))+
       ",\"magic\":"+U((ulong)PositionGetInteger(POSITION_MAGIC))+
       ",\"time_msc\":"+IntegerToString(PositionGetInteger(POSITION_TIME_MSC))+"}";
   }
   return result+"]}";
}
string TypeName(long type)
{
   switch((ENUM_ORDER_TYPE)type)
   {
      case ORDER_TYPE_BUY: return "BUY";
      case ORDER_TYPE_SELL: return "SELL";
      case ORDER_TYPE_BUY_LIMIT: return "BUY_LIMIT";
      case ORDER_TYPE_SELL_LIMIT: return "SELL_LIMIT";
      case ORDER_TYPE_BUY_STOP: return "BUY_STOP";
      case ORDER_TYPE_SELL_STOP: return "SELL_STOP";
      case ORDER_TYPE_BUY_STOP_LIMIT: return "BUY_STOP_LIMIT";
      case ORDER_TYPE_SELL_STOP_LIMIT: return "SELL_STOP_LIMIT";
      default: return "UNKNOWN";
   }
}
string OrdersData()
{
   string result="{\"orders\":[";
   bool first=true;
   for(int i=0;i<OrdersTotal();i++)
   {
      ulong ticket=OrderGetTicket(i);
      if(ticket==0 || !OrderSelect(ticket)) return "";
      string symbol=OrderGetString(ORDER_SYMBOL);
      double contract=SymbolInfoDouble(symbol,SYMBOL_TRADE_CONTRACT_SIZE);
      if(contract<=0) return "";
      if(!first) result+=",";
      first=false;
      result+="{\"ticket\":"+U(ticket)+",\"symbol\":"+Q(symbol)+
       ",\"type\":"+Q(TypeName(OrderGetInteger(ORDER_TYPE)))+
       ",\"volume\":"+N(OrderGetDouble(ORDER_VOLUME_CURRENT))+
       ",\"volume_initial\":"+N(OrderGetDouble(ORDER_VOLUME_INITIAL))+
       ",\"contract_size\":"+N(contract)+
       ",\"price\":"+PriceN(symbol,OrderGetDouble(ORDER_PRICE_OPEN))+
       ",\"sl\":"+PriceN(symbol,OrderGetDouble(ORDER_SL))+
       ",\"tp\":"+PriceN(symbol,OrderGetDouble(ORDER_TP))+
       ",\"magic\":"+U((ulong)OrderGetInteger(ORDER_MAGIC))+"}";
   }
   return result+"]}";
}
ENUM_TIMEFRAMES TF(string s)
{
   if(s=="M1") return PERIOD_M1;
   if(s=="M5") return PERIOD_M5;
   if(s=="M15") return PERIOD_M15;
   if(s=="M30") return PERIOD_M30;
   if(s=="H1") return PERIOD_H1;
   if(s=="H4") return PERIOD_H4;
   if(s=="D1") return PERIOD_D1;
   if(s=="W1") return PERIOD_W1;
   if(s=="MN1") return PERIOD_MN1;
   return PERIOD_CURRENT;
}
string RatesData(int p)
{
   string symbol=Str(p,"symbol");
   ENUM_TIMEFRAMES tf=TF(Str(p,"timeframe"));
   double count;
   if(tf==PERIOD_CURRENT || !Num(p,"count",count) || count<1 || count>10000 ||
      count!=MathFloor(count) || !SymbolSelect(symbol,true)) return "";
   MqlRates rates[];
   ArraySetAsSeries(rates,true);
   int n=CopyRates(symbol,tf,0,(int)count,rates);
   if(n<=0) return "";
   string out="{\"rates\":[";
   for(int i=0;i<n;i++)
   {
      if(i>0) out+=",";
      out+="{\"time\":"+Q(TimeToString(rates[i].time,TIME_DATE|TIME_SECONDS))+
       ",\"open\":"+PriceN(symbol,rates[i].open)+",\"high\":"+PriceN(symbol,rates[i].high)+
       ",\"low\":"+PriceN(symbol,rates[i].low)+",\"close\":"+PriceN(symbol,rates[i].close)+
       ",\"volume\":"+IntegerToString(rates[i].tick_volume)+"}";
   }
   return out+"]}";
}

bool Aligned(double value,double step)
{
   if(step<=0 || !MathIsValidNumber(value)) return false;
   double ratio=value/step;
   return MathAbs(ratio-MathRound(ratio))<=1e-7;
}
bool CanTrade()
{
   return SameAccount() && TerminalInfoInteger(TERMINAL_CONNECTED)!=0 &&
      TerminalInfoInteger(TERMINAL_TRADE_ALLOWED)!=0 && MQLInfoInteger(MQL_TRADE_ALLOWED)!=0 &&
      AccountInfoInteger(ACCOUNT_TRADE_ALLOWED)!=0 && AccountInfoInteger(ACCOUNT_TRADE_EXPERT)!=0;
}
// Only wire integrity and entry policy. Broker constraints are handled during planning.
bool LimitPayload(string symbol,string type,int p)
{
   double price=0,volume=0,sl=0,tp=0;
   if(symbol=="" || (type!="BUY_LIMIT" && type!="SELL_LIMIT")) return false;
   if(jt[p].kind!=J_OBJ || !Num(p,"price",price) || !Num(p,"volume",volume) ||
      !OptNum(p,"sl",sl) || !OptNum(p,"tp",tp)) return false;
   return price>0 && volume>0 && sl>=0 && tp>=0;
}
string ChildResult(int index,string status,int code,string message,ulong order,ulong deal,double price,double volume)
{
   return "{\"index\":"+IntegerToString(index)+",\"status\":"+Q(status)+
      ",\"retcode\":"+IntegerToString(code)+",\"message\":"+Q(message)+
      ",\"ticket\":"+U(order)+",\"deal\":"+U(deal)+
      ",\"price\":"+N(price)+",\"volume\":"+N(volume)+"}";
}
bool Uncertain(uint code)
{
   return code==0 || code==TRADE_RETCODE_TIMEOUT || code==TRADE_RETCODE_CONNECTION ||
          code==TRADE_RETCODE_ERROR || code==TRADE_RETCODE_DONE_PARTIAL;
}
string PlaceOne(int idx,string symbol,string type,int p,string comment,string &status)
{
   double price=0,volume=0,sl=0,tp=0;
   if(!Num(p,"price",price) || !Num(p,"volume",volume) ||
      !OptNum(p,"sl",sl) || !OptNum(p,"tp",tp) || sl<0 || tp<0)
   {
      status="rejected";
      return ChildResult(idx,status,-1,"Malformed order",0,0,price,volume);
   }
   if(!LimitPayload(symbol,type,p) || !CanTrade())
   {
      status="not_attempted";
      return ChildResult(idx,status,-1,"Invalid limit payload or trading unavailable",0,0,price,volume);
   }
   trade.SetExpertMagicNumber(MagicNumber);
   trade.SetTypeFilling(ORDER_FILLING_RETURN);
   if(!SameAccount()) { status="rejected"; return ChildResult(idx,status,-1,"Account changed",0,0,price,volume); }
   bool sent=type=="BUY_LIMIT"?
      trade.BuyLimit(volume,price,symbol,sl,tp,ORDER_TIME_GTC,0,comment):
      trade.SellLimit(volume,price,symbol,sl,tp,ORDER_TIME_GTC,0,comment);
   uint code=trade.ResultRetcode();
   ulong ticket=trade.ResultOrder(), deal=trade.ResultDeal();
   bool accepted=sent && (code==TRADE_RETCODE_PLACED || code==TRADE_RETCODE_DONE) && ticket>0;
   status=accepted?"accepted":(Uncertain(code) || (code==TRADE_RETCODE_PLACED || code==TRADE_RETCODE_DONE)?"uncertain":"rejected");
   // The requested lots are the accepted order quantity, not ResultVolume(),
   // which describes executions and can be zero for a pending order.
   return ChildResult(idx,status,(int)code,trade.ResultRetcodeDescription(),ticket,deal,price,volume);
}
void Progress(string id,int processed,int total,int accepted,int rejected,int uncertain)
{
   SendFrame("{\"id\":"+Q(id)+",\"account\":"+U((ulong)AccountInfoInteger(ACCOUNT_LOGIN))+
      ",\"event\":\"progress\",\"processed\":"+IntegerToString(processed)+
      ",\"total\":"+IntegerToString(total)+",\"accepted\":"+IntegerToString(accepted)+
      ",\"rejected\":"+IntegerToString(rejected)+",\"uncertain\":"+IntegerToString(uncertain)+"}");
}
string PlaceLadder(string id,int p)
{
   string symbol=Str(p,"symbol"), type=Str(p,"type");
   int a=Field(p,"orders");
   if(a<0 || jt[a].kind!=J_ARR || (type!="BUY_LIMIT" && type!="SELL_LIMIT"))
      return Reply(id,false,-1,"Invalid ladder","{}");
   int total=0;
   for(int i=a+1;i<jt[a].next;i=jt[i].next)
   {
      if(!LimitPayload(symbol,type,i) || Field(i,"type")>=0 || Field(i,"symbol")>=0)
         return Reply(id,false,-1,"Invalid ladder child","{}");
      total++;
   }
   if(total==0 || !CanTrade()) return Reply(id,false,-1,"Empty ladder or trading unavailable","{}");
   string out="{\"results\":[";
   int index=0,ok=0,bad=0,unknown=0,skipped=0;
   bool stop=false;
   for(int i=a+1;i<jt[a].next;i=jt[i].next)
   {
      string status="",row="";
      if(stop || IsStopped() || !SameAccount() || client==INVALID_SOCK)
      {
         double price=0,volume=0; Num(i,"price",price); Num(i,"volume",volume);
         status="not_attempted";
         row=ChildResult(index,status,-1,"Execution stopped; reconcile before retry",0,0,price,volume);
         skipped++;
      }
      else
      {
         row=PlaceOne(index,symbol,type,i,"LD:"+StringSubstr(id,0,18)+":"+IntegerToString(index),status);
         if(status=="accepted") ok++;
         else if(status=="rejected") bad++;
         else if(status=="not_attempted") { skipped++; stop=true; }
         else { unknown++; stop=true; }
      }
      if(index>0) out+=",";
      out+=row; index++;
      if(client!=INVALID_SOCK && SameAccount()) Progress(id,index,total,ok,bad,unknown);
   }
   out+="],\"accepted\":"+IntegerToString(ok)+",\"rejected\":"+IntegerToString(bad)+
        ",\"uncertain\":"+IntegerToString(unknown)+",\"not_attempted\":"+IntegerToString(skipped)+"}";
   return Reply(id,true,0,"",out);
}

string CancelOne(ulong ticket,int index)
{
   if(IsStopped() || client==INVALID_SOCK || !CanTrade()) return ChildResult(index,"not_attempted",-1,"Trading unavailable or account changed",ticket,0,0,0);
   if(!OrderSelect(ticket))
      return ChildResult(index,"rejected",-1,"Order not found; reconcile",ticket,0,0,0);
   bool sent=trade.OrderDelete(ticket);
   uint code=trade.ResultRetcode();
   string status=sent && code==TRADE_RETCODE_DONE && !OrderSelect(ticket)?"accepted":
      (Uncertain(code) || code==TRADE_RETCODE_DONE?"uncertain":"rejected");
   return ChildResult(index,status,(int)code,trade.ResultRetcodeDescription(),ticket,0,0,0);
}
string CancelMany(string id,int p)
{
   int a=Field(p,"tickets");
   if(a<0 || jt[a].kind!=J_ARR) return Reply(id,false,-1,"tickets array required","{}");
   ulong tickets[];
   int count=0;
   for(int i=a+1;i<jt[a].next;i=jt[i].next)
   {
      ulong ticket=0;
      if(!UIntToken(i,ticket)) return Reply(id,false,-1,"Invalid ticket","{}");
      for(int k=0;k<count;k++) if(tickets[k]==ticket) return Reply(id,false,-1,"Duplicate ticket","{}");
      ArrayResize(tickets,count+1,128); tickets[count++]=ticket;
   }
   if(count==0) return Reply(id,false,-1,"Empty ticket list","{}");
   string out="{\"results\":[";
   for(int k=0;k<count;k++)
   {
      if(k>0) out+=",";
      out+=CancelOne(tickets[k],k);
   }
   return Reply(id,true,0,"",out+"]}");
}
string PositionOp(string id,string action,int p)
{
   ulong ticket=0;
   if(!UIntToken(Field(p,"ticket"),ticket) || !PositionSelectByTicket(ticket))
      return Reply(id,false,-1,"Position not found","{}");
   if(!CanTrade()) return Reply(id,false,-1,"Trading unavailable","{}");
   string symbol=PositionGetString(POSITION_SYMBOL);
   double oldvol=PositionGetDouble(POSITION_VOLUME);
   double sl=PositionGetDouble(POSITION_SL),tp=PositionGetDouble(POSITION_TP);
   bool sent=false;
   double closevol=oldvol;
   if(action=="CLOSE_POSITION")
   {
      if(!OptNum(p,"volume",closevol) || closevol<=0 || closevol>oldvol+1e-10)
         return Reply(id,false,-1,"Invalid close volume","{}");
      if(!trade.SetTypeFillingBySymbol(symbol)) return Reply(id,false,-1,"No supported filling mode","{}");
      if(MathAbs(closevol-oldvol)<1e-10) sent=trade.PositionClose(ticket,(ulong)DeviationPoints);
      else
      {
         if(AccountInfoInteger(ACCOUNT_MARGIN_MODE)!=ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
            return Reply(id,false,-1,"Partial close is supported only on hedging accounts","{}");
         double step=SymbolInfoDouble(symbol,SYMBOL_VOLUME_STEP),vmin=SymbolInfoDouble(symbol,SYMBOL_VOLUME_MIN);
         if(!Aligned(closevol,step) || closevol<vmin-1e-10 || oldvol-closevol<vmin-1e-10)
            return Reply(id,false,-1,"Invalid partial lot volume or remaining volume","{}");
         sent=trade.PositionClosePartial(ticket,closevol,(ulong)DeviationPoints);
      }
   }
   else
   {
      if((Field(p,"sl")<0 && Field(p,"tp")<0) || !OptNum(p,"sl",sl) || !OptNum(p,"tp",tp) || sl<0 || tp<0)
         return Reply(id,false,-1,"Explicit numeric SL or TP required","{}");
      sent=trade.PositionModify(ticket,sl,tp);
   }
   uint code=trade.ResultRetcode();
   bool exists=PositionSelectByTicket(ticket), verified=false;
   if(action=="CLOSE_POSITION")
      verified=sent && code==TRADE_RETCODE_DONE && ((!exists && MathAbs(oldvol-closevol)<1e-9) || (exists && MathAbs(PositionGetDouble(POSITION_VOLUME)-(oldvol-closevol))<1e-9));
   else
      verified=sent && (code==TRADE_RETCODE_DONE || code==TRADE_RETCODE_NO_CHANGES) && exists &&
         MathAbs(PositionGetDouble(POSITION_SL)-sl)<1e-9 && MathAbs(PositionGetDouble(POSITION_TP)-tp)<1e-9;
   string data="{\"ticket\":"+U(ticket)+",\"verified\":"+B(verified)+
      ",\"close_price\":"+N(trade.ResultPrice())+",\"sl\":"+N(sl)+",\"tp\":"+N(tp)+"}";
   return Reply(id,verified,(int)code,verified?"":trade.ResultRetcodeDescription(),data);
}
string ModifyPending(string id,int p)
{
   ulong ticket=0;
   if(!UIntToken(Field(p,"ticket"),ticket) || !OrderSelect(ticket))
      return Reply(id,false,-1,"Order not found","{}");
   if(!CanTrade()) return Reply(id,false,-1,"Trading unavailable","{}");
   if(Field(p,"volume")>=0) return Reply(id,false,-1,"MT5 cannot modify pending order volume","{}");
   double price=OrderGetDouble(ORDER_PRICE_OPEN),sl=OrderGetDouble(ORDER_SL),tp=OrderGetDouble(ORDER_TP);
   if(!OptNum(p,"price",price) || !OptNum(p,"sl",sl) || !OptNum(p,"tp",tp) || price<=0 || sl<0 || tp<0)
      return Reply(id,false,-1,"Invalid price, SL or TP","{}");
   long type=OrderGetInteger(ORDER_TYPE);
   if(type!=ORDER_TYPE_BUY_LIMIT && type!=ORDER_TYPE_SELL_LIMIT)
      return Reply(id,false,-1,"Only limit order modifications supported","{}");
   bool sent=trade.OrderModify(ticket,price,sl,tp,(ENUM_ORDER_TYPE_TIME)OrderGetInteger(ORDER_TYPE_TIME),
                  (datetime)OrderGetInteger(ORDER_TIME_EXPIRATION),OrderGetDouble(ORDER_PRICE_STOPLIMIT));
   uint code=trade.ResultRetcode();
   bool verified=sent && (code==TRADE_RETCODE_DONE || code==TRADE_RETCODE_NO_CHANGES) && OrderSelect(ticket) &&
      MathAbs(OrderGetDouble(ORDER_PRICE_OPEN)-price)<1e-9 && MathAbs(OrderGetDouble(ORDER_SL)-sl)<1e-9 &&
      MathAbs(OrderGetDouble(ORDER_TP)-tp)<1e-9;
   return Reply(id,verified,(int)code,verified?"":trade.ResultRetcodeDescription(),"{\"ticket\":"+U(ticket)+",\"verified\":"+B(verified)+"}");
}

// Durable request marker: never automatically replay writes after a disconnect.
// Records are installation-local in the terminal's MQL5/Files directory.
string BasePath(string id) { return "LocalDexMT5_"+IntegerToString(active_account)+"_"+id; }
bool SaveText(string file,string value)
{
   int h=FileOpen(file,FILE_WRITE|FILE_TXT|FILE_ANSI,0,CP_UTF8);
   if(h==INVALID_HANDLE) return false;
   uint n=FileWriteString(h,value);
   FileFlush(h);
   FileClose(h);
   uchar bytes[];
   int expected=StringToCharArray(value,bytes,0,WHOLE_ARRAY,CP_UTF8)-1;
   return expected>0 && n==(uint)expected;
}
string LoadText(string file)
{
   int h=FileOpen(file,FILE_READ|FILE_TXT|FILE_ANSI,0,CP_UTF8);
   if(h==INVALID_HANDLE) return "";
   string s=FileReadString(h);
   FileClose(h);
   return s;
}
bool IsWrite(string action)
{
   return action=="TRADE" || action=="PLACE_LADDER" || action=="CANCEL_ORDER" ||
      action=="CANCEL_ORDERS" || action=="CLOSE_POSITION" || action=="MODIFY_POSITION" || action=="MODIFY_ORDER";
}
string Execute(string id,string action,int p)
{
   string data="";
   if(action=="HEARTBEAT")
      data="{\"version\":\"3.00\",\"login\":"+U((ulong)active_account)+",\"port\":"+IntegerToString(ServerPort)+"}";
   else if(action=="GET_ACCOUNT") data=AccountData();
   else if(action=="GET_SYMBOLS") data=SymbolsData(p);
   else if(action=="GET_SYMBOL_INFO") data=SymbolData(Str(p,"symbol"));
   else if(action=="GET_TICK") { MqlTick tick; if(Quote(Str(p,"symbol"),tick)) data=TickData(Str(p,"symbol"),tick); }
   else if(action=="GET_POSITIONS") data=PositionsData();
   else if(action=="GET_ORDERS") data=OrdersData();
   else if(action=="GET_DATA") data=RatesData(p);
   else if(action=="PLACE_LADDER") return PlaceLadder(id,p);
   else if(action=="TRADE")
   {
      string status="";
      data=PlaceOne(0,Str(p,"symbol"),Str(p,"type"),p,"LD:"+StringSubstr(id,0,24),status);
      return Reply(id,status=="accepted",status=="accepted"?0:-1,status=="accepted"?"":"Order not confirmed",data);
   }
   else if(action=="CANCEL_ORDER")
   {
      ulong ticket=0;
      if(!UIntToken(Field(p,"ticket"),ticket)) return Reply(id,false,-1,"Ticket required","{}");
      // A cancellation uses the same per-ticket result envelope as a ladder child.
      data=CancelOne(ticket,0);
      bool ok=StringFind(data,"\"status\":\"accepted\"")>=0;
      return Reply(id,ok,ok?0:-1,ok?"":"Cancellation not confirmed",data);
   }
   else if(action=="CANCEL_ORDERS") return CancelMany(id,p);
   else if(action=="CLOSE_POSITION" || action=="MODIFY_POSITION") return PositionOp(id,action,p);
   else if(action=="MODIFY_ORDER") return ModifyPending(id,p);
   else if(action=="GET_REQUEST_STATUS")
   {
      string target=Str(p,"request_id");
      if(!SafeId(target)) return Reply(id,false,-1,"Invalid request ID","{}");
      string base=BasePath(target);
      string saved=LoadText(base+".result");
      if(FileIsExist(base+".done") && saved!="") data="{\"state\":\"completed\",\"response\":"+saved+"}";
      else if(FileIsExist(base+".started")) data="{\"state\":\"uncertain\"}";
      else data="{\"state\":\"not_found\"}";
   }
   else return Reply(id,false,-1,"Unknown action","{}");
   if(data=="") return Reply(id,false,-1,"Broker data unavailable or invalid request","{}");
   return Reply(id,true,0,"",data);
}
void Dispatch(string line)
{
   if(!Parse(line)) { SendFrame(Reply("",false,-1,"Invalid JSON","{}")); return; }
   string id=Str(0,"id"),action=Str(0,"action");
   ulong account=0;
   int p=Field(0,"params");
   if(!SafeId(id) || p<0 || jt[p].kind!=J_OBJ || !UIntToken(Field(0,"account"),account))
   { SendFrame(Reply(id,false,-1,"id, account and params required","{}")); return; }
   active_account=session_login;
   if(!SameAccount() || account!=(ulong)active_account)
   { SendFrame(Reply(id,false,-1,"ACCOUNT_IDENTITY_MISMATCH","{}")); return; }
   bool writing=IsWrite(action);
   string base=BasePath(id);
   if(writing)
   {
      if(!CanTrade()) { SendFrame(Reply(id,false,-1,"Trading unavailable","{}")); return; }
      if(FileIsExist(base+".started") || FileIsExist(base+".result"))
      { SendFrame(Reply(id,false,-1,"Duplicate request; use GET_REQUEST_STATUS","{}")); return; }
      if(!SaveText(base+".started",action))
      { SendFrame(Reply(id,false,-1,"Cannot persist request marker; no order sent","{}")); return; }
   }
   string response=Execute(id,action,p);
   if(writing)
   {
      bool saved=SaveText(base+".result",response);
      if(saved) saved=SaveText(base+".done","complete");
      if(!saved) Print("Request result persistence failed: ",id,"; reconcile broker state before retry");
   }
   if(!SameAccount()) { Disconnect(); return; }
   SendFrame(response);
}
