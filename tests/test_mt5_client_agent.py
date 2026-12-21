"""Offline regression tests — no broker or real .env access."""
import json
import socket
import time
import threading
from decimal import Decimal
import tempfile
from contextlib import contextmanager
import unittest
from pathlib import Path
from unittest.mock import patch
from plugins.trade.agents import x_mt5_agent as A

@contextmanager
def endpoint(tmp_path):
    state = {"calls": [], "login": "123", "fail_orders": False, "disconnect_ladder": False, "cancelled": set()}
    def serve(sock, login):
        with sock, sock.makefile("rb") as rfile, sock.makefile("wb", buffering=0) as wfile:
            wfile.write((json.dumps({"event":"hello", "version":state.get("version","3.00"), "account":login,"server":"Demo"})+"\n").encode())
            for line in rfile:
                req = json.loads(line)
                state["calls"].append(req)
                action = req["action"]
                p = req["params"]
                data = {}
                success = req["account"] == login
                if success:
                    if action == "GET_ACCOUNT":
                        data = {"login": state.get("response_login",login), "currency": "USD", "balance": 5000,
                                "equity": 5100, "margin": 50, "free_margin": 5050, "limit_orders": 200}
                        data.update(state.get("account_data",{}))
                    elif action == "GET_SYMBOLS":
                        data={"symbols":state.get("symbols",["HYPEUSD"])}
                    elif action == "GET_SYMBOL_INFO":
                        data = {"symbol":"HYPEUSD", "contract_size":100, "volume_min":0.01,
                                "volume_step":0.01, "volume_max":10, "volume_limit":50,
                                "tick_size":0.01, "digits":2, "stops_level":0,"point":0.01,
                                "bid":70,"ask":71,"orders_total":2,"limit_orders":200,
                                "currency_base":"HYPE","currency_profit":"USD"}
                        data["currency_base"]=state.get("base","HYPE")
                        data["symbol"]=p["symbol"]
                    elif action in ("GET_TICK","GET_DATA"):
                        success=p["symbol"] in state.get("symbols",["HYPEUSD"])
                        data=state.get("tick",{"bid":70,"ask":71,"last":70.5}) if action=="GET_TICK" else {"rates":[]}
                    elif action == "GET_POSITIONS":
                        data = {"positions":[
                            {"ticket":"1","symbol":"HYPEUSD","type":"SELL","volume":0.1,"contract_size":100,"open_price":65,"profit":10,"currency":"USD","tp":54,"sl":0},
                            {"ticket":"2","symbol":"HYPEUSD","type":"SELL","volume":0.2,"contract_size":100,"open_price":68,"profit":20,"currency":"USD","tp":54,"sl":0},
                            {"ticket":"3","symbol":"HYPEUSD","type":"BUY","volume":0.3,"contract_size":100,"open_price":60,"profit":30,"currency":"USD","tp":0,"sl":0}]}
                        if "position_currency" in state:
                            for i,row in enumerate(data["positions"]):
                                row.update(currency=state["position_currency"],profit=state["profits"][i],swap=-123.4)
                    elif action == "GET_ORDERS":
                        success = not state["fail_orders"]
                        data = {"orders":[
                            {"ticket":"4","symbol":"HYPEUSD","type":"SELL_LIMIT","volume":0.1,"contract_size":100,"price":80},
                            {"ticket":"5","symbol":"HYPEUSD","type":"SELL_STOP","volume":0.2,"contract_size":100,"price":60}]}
                        data["orders"] = [r for r in data["orders"] if r["ticket"] not in state["cancelled"]]
                    elif action == "CANCEL_ORDERS":
                        state["cancelled"].update(p["tickets"])
                        data = {"results":[{"ticket":t,"status":"accepted"} for t in p["tickets"]]}
                    elif action == "PLACE_LADDER":
                        if state["disconnect_ladder"]:
                            return
                        progress = {"id":req["id"],"account":login,"event":"progress",
                                    "accepted":1,"total":len(p["orders"])}
                        wfile.write((json.dumps(progress)+"\n").encode())
                        statuses=state.get("statuses",["accepted"]*len(p["orders"]))
                        data = {"results":[dict(order,index=i,status=statuses[i],retcode=10008,
                                                ticket=str(100 if state.get("duplicate") else 100+i))
                                           for i,order in enumerate(p["orders"])]}
                    elif action == "TRADE":
                        data = {"status":"accepted","ticket":"101","price":p["price"],"volume":p["volume"]}
                    elif action == "GET_REQUEST_STATUS":
                        data = {"state":"not_found"}
                    else:
                        success=False
                resp = {"id":req["id"],"account":login,"success":success,"data":data,
                        "error_code":0 if success else -1,"error_message":"" if success else "test failure"}
                # Deliberately split every response across TCP writes.
                wire=(json.dumps(resp)+"\n").encode()
                wfile.write(wire[:7]); wfile.write(wire[7:])
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1",0))
        port=reserve.getsockname()[1]
    stop=threading.Event()
    wrong_calls=[]
    def runner():
        while not stop.is_set():
            try:
                sock=socket.create_connection(("127.0.0.1",port),timeout=.1)
            except OSError:
                stop.wait(.01)
                continue
            try:
                sock.settimeout(2)
                serve(sock,state["login"])
            except OSError:
                pass
            stop.wait(.02)
    def wrong_runner():
        while not stop.is_set():
            try:
                with socket.create_connection(("127.0.0.1",port),timeout=.1) as sock:
                    sock.sendall(b'{"event":"hello","version":"3.00","account":"999"}\n')
                    data=sock.recv(4096)
                    if data:
                        wrong_calls.append(data)
            except OSError:
                pass
            stop.wait(.01)
    threads=[threading.Thread(target=fn,daemon=True) for fn in (wrong_runner,runner)]
    env=tmp_path/".env"
    env.write_text("MT5_DEMO_ACCOUNT=123\nMT5_OTHER_ACCOUNT=456\n")
    state["wrong_calls"]=wrong_calls
    state["port"]=port
    with patch.object(A,"_BIND_HOST","127.0.0.1"), patch.object(A,"env_file",lambda:env), patch.object(A,"_DEFAULT_PORT",port), patch.object(A,"_CONNECT_TIMEOUT",.5):
        for t in threads:t.start()
        try:
            yield state,env
        finally:
            stop.set()
            for t in threads:t.join(1)

def run(operation, **kw):
    return A.execute({"account":"demo","operation":operation,**kw})

class TestMT5ClientAgent(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        context=endpoint(Path(self.temp.name))
        self.mock_endpoint=context.__enter__()
        self.addCleanup(context.__exit__,None,None,None)

    def ladder(self, count=2, side="buy", change=None, progress=None):
        from plugins.trade import ladder_math as lm
        import copy
        instrument=A._mt5_ladder_constraint_snapshot(
            A._lookup_account("demo"), "HYPE", "HYPEUSD.c",
            dict(contract_size=100,volume_min=.01,volume_max=10,volume_step=.01,tick_size=.01))
        children=[{"price":str(1000-i if side=="buy" else 1000+i),"size":str(i+2)} for i in range(count)]
        plan={"instrument":instrument,"children":children}
        sealed=copy.deepcopy(plan)
        if change:
            change(plan)
        # Exercise the actual confirmed_futures_children consumer. Isolate only the seal.
        with patch.object(lm,"seal_confirmed_futures_plan",return_value=sealed):
            return run("ladder",symbol="HYPE",side=side,order_count=count,
                       total_volume=str(sum(i+2 for i in range(count))),
                       start_price="1000",end_price=children[-1]["price"],
                       confirmed_plan=plan,on_progress=progress)

    def test_asset_resolution_tick_and_ladder(self):
        state,_ = self.mock_endpoint
        for sym,native,others in [
            ("BTC","BTCUSD",["BTCUSD.m","BTCEUR"]),
            ("BTC","BTCUSD.c",[]),
            ("HYPE","HYPEUSD",[])]:
            state.update(symbols=others+[native],base="USD")
            r=run("resolve_instrument",symbol=sym)
            assert r.success and r.instrument.native_symbol==native
            assert (r.instrument.base,r.instrument.quote)==(sym,"USD")
            m=run("market_price",symbol=sym)
            assert m.success and m.market_price.native_symbol==native
            assert m.market_price.price=="70.5"
            assert state["calls"][-1]["params"]["symbol"]==native
            assert A.ladder_constraints(dict(account="demo",symbol=sym))["native_symbol"]==native

    def test_suffix_ambiguity(self):
        state,_=self.mock_endpoint
        state["symbols"]=["BTCUSD.c","BTCUSD.pro"]
        assert run("market_price",symbol="BTC").error.code=="INSTRUMENT_AMBIGUOUS"
        assert not run("new_order",symbol="BTC",price=60,volume=1,side="buy").success
        assert not any(c["action"] in ("GET_TICK","TRADE") for c in state["calls"])

    def test_native_punctuation(self):
        assert A._match_broker_symbols("BTCUSD.c",["BTCUSDC"])==(None,[])
        assert A._match_broker_symbols("BTCUSD.c",["BTCUSDC","BTCUSD.c"])[0]=="BTCUSD.c"

    def test_mapping(self):
        match=A._match_broker_symbols
        assert match("BTC",["BTCUSD","BTCUSD.c"],"BTCUSD.c")[0]=="BTCUSD.c"
        assert match("BTC",["BTCUSD"],"BTCUSD.c")== (None,[])

    def test_candle_symbol(self):
        state,_=self.mock_endpoint
        state["symbols"]=["BTCUSD.c"]
        assert run("candles",symbol="BTC").data["symbol"]=="BTCUSD.c"
        assert state["calls"][-1]["params"]["symbol"]=="BTCUSD.c"

    def test_invalid_quote(self):
        state,_=self.mock_endpoint
        state["tick"]={"bid":0,"ask":0}
        assert run("market_price",symbol="HYPE").error.code=="MARKET_PRICE_UNAVAILABLE"

    def test_mt5_remaining_capacity(self):
        from plugins.trade.ladder_math import prepare_futures_ladder_plan

        creds={"alias":"demo","account_no":"123"}

        info=dict(
            contract_size=1,
            volume_step=.01,
            volume_min=.01,
            volume_max=100,
            tick_size=.01,
            limit_orders=500
        )

        for used,available in [
            (38,462),
            (159,341),
            (500,0),
            (501,0)
        ]:
            info["orders_total"]=used

            snap=A._mt5_ladder_constraint_snapshot(
                creds,"BTC","BTCUSD",info
            )

            self.assertEqual(snap["maximum_orders"],available)
            self.assertEqual(snap["max_orders"],available)

            req=dict(
                exchange="mt5",
                account="demo",
                symbol="BTC",
                side="buy",
                distribution="uniform",
                start_price="42000",
                end_price="41000",
                total_volume="10",
                order_count=available+1
            )

            with self.assertRaisesRegex(
                ValueError,"INVALID_LADDER_ORDER_COUNT"
            ):
                prepare_futures_ladder_plan(req,snap)

    def test_one_ladder_no_refresh(self):
        state,_=self.mock_endpoint
        r=self.ladder()
        assert r.success and r.ladder.verified and r.ladder.submitted_volume=="5",r
        assert r.ladder.batch_count==0
        assert [x["action"] for x in state["calls"]]==["GET_ACCOUNT","PLACE_LADDER"]
        assert state["calls"][-1]["params"]=={
            "symbol":"HYPEUSD.c","type":"BUY_LIMIT",
            "orders":[{"price":1000,"volume":0.02},{"price":999,"volume":0.03}]}

    def test_large_sell_ladder(self):
        state,_=self.mock_endpoint
        r=self.ladder(175,"sell")
        assert r.success and r.ladder.submitted_order_count==175,r
        assert len(state["calls"])==2 and state["calls"][-1]["params"]["type"]=="SELL_LIMIT"
        assert len(state["calls"][-1]["params"]["orders"])==175

    def test_changed_children_rejected_before_connection(self):
        state,_=self.mock_endpoint
        r=self.ladder(change=lambda plan: plan["children"][0].update(price="1234"))
        assert not r.success and not state["calls"]

    def test_wrong_account_rejected_before_connection(self):
        state,_=self.mock_endpoint
        r=self.ladder(change=lambda plan: plan["instrument"].update(account_no="456"))
        assert not r.success and not state["calls"]

    def test_account_changed_before_ladder(self):
        state,_=self.mock_endpoint
        state["response_login"]="456"
        assert not self.ladder().success
        assert [x["action"] for x in state["calls"]]==["GET_ACCOUNT"]

    def test_disconnect_no_retry(self):
        state,_=self.mock_endpoint
        state["disconnect_ladder"]=True
        r=self.ladder()
        assert not r.success and r.ladder.uncertain_child_count==2
        assert r.data["request_id"]==state["calls"][-1]["id"]
        assert len(state["calls"])==2

    def test_partial_with_rejection(self):
        state,_=self.mock_endpoint
        state["statuses"]=["accepted","rejected"]
        r=self.ladder()
        assert r.ladder.partial and not r.ladder.verified and r.ladder.submitted_volume=="2"
        assert r.ladder.rejected_child_count==1 and r.data["vwap"]=="1000"

    def test_uncertain_and_skipped(self):
        state,_=self.mock_endpoint
        state["statuses"]=["accepted","uncertain","not_attempted"]
        r=self.ladder(3)
        assert not r.success and r.ladder.partial and r.ladder.uncertain_child_count==1
        assert r.ladder.not_attempted_child_count==1 and r.ladder.submitted_volume=="2"
        assert len(state["calls"])==2 and r.data["request_id"]

    def test_old_protocol_ignored(self):
        state,_=self.mock_endpoint
        state["version"]="2.00"
        assert not run("balance").success and not state["calls"]

    def test_duplicate_ticket_is_uncertain(self):
        state,_=self.mock_endpoint
        state["duplicate"]=True
        r=self.ladder()
        assert not r.success and r.ladder.uncertain_child_count==1 and not r.ladder.verified

    def test_plan_and_execute_separate_sessions(self):
        state,_=self.mock_endpoint
        snapshot=A.ladder_constraints({"account":"demo","symbol":"HYPEUSD"})
        assert snapshot["account_no"]=="123" and Decimal(snapshot["contract_size"])==100
        assert Decimal(snapshot["size_increment"])==1
        with socket.socket() as sock:
            assert sock.connect_ex(("127.0.0.1",state["port"]))!=0
        assert self.ladder().success
        assert [x["action"] for x in state["calls"]]==[
            "GET_ACCOUNT","GET_SYMBOLS","GET_SYMBOL_INFO","GET_ACCOUNT","PLACE_LADDER"]

    def test_usc_account_monetary_fields(self):
        state,_=self.mock_endpoint
        state["account_data"]=dict(currency="USC",balance=562296.32,equity=769225.45,
                                   margin=1898.94,free_margin=767326.51,leverage=500)
        r=run("balance")
        assert r.success and r.balance.unit=="USD" and r.balance.value=="5622.96"
        assert r.portfolio_summary.unit=="USD"
        assert r.portfolio_summary.account_value=="7692.25"
        assert r.portfolio_summary.margin_used=="18.99"
        assert r.portfolio_summary.withdrawable=="7673.27"
        assert r.data["native_currency"]=="USC" and r.data["native_amounts"]["balance"]=="562296.32"
        assert r.data["amounts"]["balance"]=="5622.9632"
        assert r.data["leverage"]==500 and "realized_pnl" not in r.data
        assert [x["action"] for x in state["calls"]]==["GET_ACCOUNT"]

    def test_usd_unscaled(self):
        state,_=self.mock_endpoint
        state["account_data"]=dict(currency="USD",balance=4716.46,equity=5043.51,free_margin=4763.55)
        r=run("balance")
        assert r.balance.value=="4716.46" and r.balance.unit=="USD"
        assert r.portfolio_summary.account_value=="5043.51"
        assert r.portfolio_summary.withdrawable=="4763.55"

    def test_usc_aggregate_before_rounding(self):
        state,_=self.mock_endpoint
        state["account_data"]={"currency":"USC"}
        state["position_currency"]="USC"
        state["profits"]=[0.49,0.49,-1234.56]
        r=run("positions_orders")
        assert r.success,r
        short=next(x for x in r.positions if x.side=="short")
        long=next(x for x in r.positions if x.side=="long")
        assert short.pnl==short.pnl_usd=="0.01"
        assert long.pnl==long.pnl_usd=="-12.35"
        assert short.size=="30" and short.entry_price=="67" and short.tp=="54"
        assert r.order_groups[0].total_size=="10" and r.order_groups[0].vwap=="80"
        leg=r.data["position_legs"][0]
        assert leg["native_amounts"]=={"profit":"0.49","swap":"-123.4"}
        assert leg["native_currency"]=="USC" and leg["currency"]=="USD"
        assert leg["swap_usd"]=="-1.234"
        assert [x["action"] for x in state["calls"]]==["GET_ACCOUNT","GET_POSITIONS","GET_ORDERS"]
        json.dumps(r.to_dict(),allow_nan=False)

    def test_usc_mismatched_leg_currency(self):
        state,_=self.mock_endpoint
        state["account_data"]={"currency":"USC"}
        assert not run("positions_orders").success

    def test_usc_no_ladder_rescaling(self):
        state,_=self.mock_endpoint
        state["account_data"]={"currency":"USC"}
        r=self.ladder()
        assert r.success and r.ladder.submitted_volume=="5"
        assert state["calls"][-1]["params"]["orders"]==[
            {"price":1000,"volume":0.02},{"price":999,"volume":0.03}]

    def test_optional_realized_pnl_if_supplied(self):
        state,_=self.mock_endpoint
        state["account_data"]={"currency":"USC","realized_pnl":-1200}
        r=run("balance")
        assert r.data["realized_pnl"]=="-12.00"
        assert r.data["native_amounts"]["realized_pnl"]=="-1200"

    def test_invalid_money_is_not_zero(self):
        state,_=self.mock_endpoint
        state["account_data"]={"currency":"USC","equity":None}
        assert not run("balance").success

    def test_assets_and_vwap(self):
        endpoint=self.mock_endpoint
        r=run("positions_orders")
        assert r.success
        short=next(x for x in r.positions if x.side=="short")
        assert Decimal(short.size)==30
        assert Decimal(short.entry_price)==67
        assert short.pnl_usd=="30.00"
        assert short.tp=="54"
        assert len(r.positions)==2
        assert {g.display_type:g.total_size for g in r.order_groups}=={"LIMIT":"10","STOP":"20"}

    def test_identity_mismatch(self):
        state,_=self.mock_endpoint
        state["response_login"]="999"
        assert not run("balance").success
        assert [x["action"] for x in state["calls"]]==["GET_ACCOUNT"]
        assert not state["wrong_calls"]

    def test_hello_mismatch_never_receives_commands(self):
        state,_=self.mock_endpoint
        state["login"]="999"
        assert not run("balance").success
        assert not state["calls"]
        assert not state["wrong_calls"]

    def test_listener_closes_after_read_or_failure(self):
        state,_=self.mock_endpoint
        assert run("balance").success
        with socket.socket() as sock:
            sock.settimeout(.1)
            assert sock.connect_ex(("127.0.0.1",state["port"]))!=0
        state["login"]="999"
        assert not run("balance").success
        with socket.socket() as sock:
            sock.settimeout(.1)
            assert sock.connect_ex(("127.0.0.1",state["port"]))!=0
        state["login"]="123"
        assert run("balance").success

    def test_missing_orders_never_zero(self):
        endpoint=self.mock_endpoint
        state,_=endpoint
        state["fail_orders"]=True
        assert not run("positions_orders").success

    def test_shared_port_two_accounts(self):
        state,_=self.mock_endpoint
        assert A.list_accounts()==["demo","other"]
        assert run("balance").success
        state["login"]="456"
        r=A.execute({"account":"other","operation":"balance"})
        assert r.success
        assert [x["account"] for x in state["calls"]]==["123","456"]
        assert not state["wrong_calls"]

    def test_pending_volume_and_market_rejection(self):
        endpoint=self.mock_endpoint
        state,_=endpoint
        r=run("new_order",symbol="HYPEUSD",side="buy",price="60",volume="2",order_type="limit")
        assert r.success and r.order.submitted_volume=="2"
        assert [q for q in state["calls"] if q["action"]=="TRADE"][0]["params"]["volume"]==0.02
        before=len(state["calls"])
        assert not run("new_order",symbol="HYPEUSD",side="buy",price=60,volume=2,order_type="market").success
        assert len(state["calls"])==before

    def test_exact_group_cancel(self):
        state,_=self.mock_endpoint
        r=run("cancel_orders",symbol="HYPEUSD",side="sell",tickets=["4"])
        assert r.success and r.cancel_group.verified
        assert state["cancelled"]=={"4"}
        assert len([q for q in state["calls"] if q["action"]=="CANCEL_ORDERS"])==1

    def test_duplicate_cancel_tickets_rejected(self):
        state,_=self.mock_endpoint
        assert not run("cancel_orders",symbol="HYPEUSD",side="sell",tickets=["4","4"]).success
        assert not any(q["action"]=="CANCEL_ORDERS" for q in state["calls"])

if __name__=="__main__":
    unittest.main()
