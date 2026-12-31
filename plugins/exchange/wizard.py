"""Telegram exchange-scoped management wizard."""

import asyncio
import secrets
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from plugins.trade.runtime import get_futures_desk
from .exchange_aggregates import (
    OPERATIONS,
    parse_position_price,
    validate_group,
    execute_position_operation,
)

from .exchange_aggregates import (
    account_name,
    collect_balances,
    collect_positions_orders,
    render_positions_orders,
    render_cancel_confirmation,
    cancellation_fingerprint,
    cancellation_scope_safe,
    execute_group_cancellation,
    order_group_label,
    position_group_label,
    position_fingerprint,
    render_position_detail,
    discover_accounts,
    discover_exchanges,
    render_balances,
)


@dataclass
class Session:
    token: str = field(
        default_factory=lambda: secrets.token_hex(6)
    )
    exchanges: list = field(default_factory=list)
    exchange: str = ""
    accounts: list = field(default_factory=list)
    message_id: int = 0
    snapshot: object = None
    selected_group: object = None
    confirmation: object = None
    confirmation_token: str = ''
    cancel_page: int = 0
    manage_page: int = 0
    selected_position: object = None
    position_confirmation: object = None
    position_operation: str = ""
    position_price: object = None
    position_token: str = ""
    screen: str = 'exchanges'
    pages: list = field(default_factory=list)


class ExchangeWizard:

    def __init__(self):
        self.sessions = {}

    def reset(self, key):
        self.sessions.pop(key, None)

    def button(self, state, label, action):
        return InlineKeyboardButton(
            label,
            callback_data=f"exchange:{state.token}:{action}",
        )

    def exchange_menu(self, state):
        buttons = [
            self.button(state, exchange, f"select:{index}")
            for index, exchange in enumerate(state.exchanges)
        ]

        rows = [
            buttons[i:i + 3]
            for i in range(0, len(buttons), 3)
        ]

        rows.append([
            self.button(state, "Exit", "exit")
        ])

        return (
            "Trade\n\nSelect exchange:"
            if buttons else
            "Trade\n\nNo exchange agents discovered.",
            InlineKeyboardMarkup(rows),
        )

    def action_menu(self, state):
        names = ", ".join(
            account_name(a) for a in state.accounts
        )

        text = (
            f"Trade\n\nExchange: {state.exchange}\n"
            f"Account: {names or 'None discovered'}"
        )

        rows = []

        if state.accounts:
            rows.extend([
                [
                    self.button(state, "Balance", "balance"),
                    self.button(
                        state, "Positions & Orders", "positions"
                    ),
                ],
                [
                    self.button(
                        state, "Cancel Orders", "cancel"
                    ),
                    self.button(
                        state,
                        "Positions Management",
                        "manage",
                    ),
                ],
            ])

        rows.append([
            self.button(state, "« Back", "exchanges"),
            self.button(state, "Exit", "exit"),
        ])

        return text, InlineKeyboardMarkup(rows)

    def cancel_menu(self, state, page=0):
        snapshot = state.snapshot
        groups = snapshot.orders
        page_size = 12

        last_page = max(
            0, (len(groups) - 1) // page_size
        )
        page = min(max(page, 0), last_page)

        state.cancel_page = page
        state.screen = "cancel_list"
        state.selected_group = None
        state.confirmation = None
        state.confirmation_token = ""

        lines = [
            "Cancel Orders",
            "",
            f"Exchange: {state.exchange}",
            "Account: " + ", ".join(
                account_name(a) for a in state.accounts
            ),
            "",
        ]

        if snapshot.order_failures:
            lines.extend([
                "⚠️ Orders incomplete",
                "Unavailable: " + ", ".join(
                    account_name(a)
                    for a in snapshot.order_failures
                ),
                "",
            ])

        if not groups:
            lines.append("No reported open orders.")

        rows = []

        start = page * page_size
        end = min(start + page_size, len(groups))

        for index in range(start, end):
            group = groups[index]

            rows.append([
                self.button(
                    state,
                    order_group_label(
                        group, len(state.accounts)
                    ),
                    f"group:{index}",
                )
            ])

        navigation = []

        if page > 0:
            navigation.append(
                self.button(
                    state, "« Previous",
                    f"cancelpage:{page - 1}"
                )
            )

        if page < last_page:
            navigation.append(
                self.button(
                    state, "Next »",
                    f"cancelpage:{page + 1}"
                )
            )

        if navigation:
            rows.append(navigation)
            lines.append(
                f"Page {page + 1}/{last_page + 1}"
            )

        rows.extend([
            [self.button(state, "Refresh", "cancel")],
            [self.button(state, "« Back", "actions")],
        ])

        return (
            "\n".join(lines).rstrip(),
            InlineKeyboardMarkup(rows),
        )

    def cancel_confirmation(self, state, index):
        group = state.snapshot.orders[index]

        if not cancellation_scope_safe(
            state.snapshot, group
        ):
            return (
                "⚠️ This group cannot be safely cancelled "
                "through exchange management. "
                "Use the existing account-level /trade wizard.",
                InlineKeyboardMarkup([
                    [self.button(
                        state, "« Back",
                        f"cancelpage:{state.cancel_page}"
                    )]
                ]),
            )

        state.selected_group = group
        state.confirmation = cancellation_fingerprint(group)
        state.confirmation_token = secrets.token_hex(6)
        state.screen = "cancel_confirm"

        text = render_cancel_confirmation(
            state.snapshot, group
        )

        text += (
            "\n\nCancels matching live orders "
            "on the listed accounts after revalidation."
        )

        rows = [
            [
                self.button(
                    state,
                    "✅ Confirm Cancel",
                    f"confirm:{state.confirmation_token}",
                )
            ],
            [
                self.button(
                    state, "« Back",
                    f"cancelpage:{state.cancel_page}",
                )
            ],
        ]

        return text, InlineKeyboardMarkup(rows)

    def management_menu(self, state, page=0):
        snapshot = state.snapshot
        groups = snapshot.positions
        page_size = 12

        last_page = max(
            0, (len(groups) - 1) // page_size
        )

        page = min(max(page, 0), last_page)

        state.manage_page = page
        state.screen = "manage_list"
        state.selected_position = None
        state.position_confirmation = None

        lines = [
            "Positions Management",
            "",
            f"Exchange: {state.exchange}",
            "Account: " + ", ".join(
                account_name(a) for a in state.accounts
            ),
        ]

        if snapshot.position_failures:
            lines.extend([
                "",
                "⚠️ Positions incomplete:",
                ", ".join(
                    account_name(a)
                    for a in snapshot.position_failures
                ),
            ])

        if not groups:
            lines.extend([
                "",
                "No reported open positions.",
            ])

        rows = []

        start = page * page_size
        end = min(start + page_size, len(groups))

        for index in range(start, end):
            rows.append([
                self.button(
                    state,
                    position_group_label(
                        groups[index],
                        len(state.accounts),
                        snapshot.position_failures,
                    ),
                    f"position:{index}",
                )
            ])

        navigation = []

        if page > 0:
            navigation.append(
                self.button(
                    state, "« Previous",
                    f"managepage:{page - 1}",
                )
            )

        if page < last_page:
            navigation.append(
                self.button(
                    state, "Next »",
                    f"managepage:{page + 1}",
                )
            )

        if navigation:
            rows.append(navigation)
            lines.append(
                f"Page {page + 1}/{last_page + 1}"
            )

        rows.extend([
            [self.button(state, "Refresh", "manage")],
            [self.button(state, "« Back", "actions")],
        ])

        return (
            "\n".join(lines),
            InlineKeyboardMarkup(rows),
        )

    def position_detail(self, state, index):
        group = state.snapshot.positions[index]

        state.selected_position = group
        state.position_confirmation = position_fingerprint(group)
        state.screen = "position_detail"
        state.position_operation = ""
        state.position_price = None
        state.position_token = ""

        rows = []

        try:
            validate_group(state.snapshot, group)
            capabilities = set(
                get_futures_desk().capabilities(
                    state.exchange
                )
            )
        except ValueError as exc:
            capabilities = set()
            unavailable_reason = str(exc)
        except Exception:
            capabilities = set()
            unavailable_reason = "Position management validation unavailable."
        else:
            unavailable_reason = ""

        protection_buttons = []

        if "set_tp" in capabilities:
            protection_buttons.append(
                self.button(state, "Set TP", "settp")
            )

        if "set_sl" in capabilities:
            protection_buttons.append(
                self.button(state, "Set SL", "setsl")
            )

        if protection_buttons:
            rows.append(protection_buttons)

        if "close_position" in capabilities:
            rows.append([
                self.button(
                    state,
                    "Close Positions",
                    "closepositions",
                )
            ])

        rows.append([
            self.button(
                state, "« Back",
                f"managepage:{state.manage_page}",
            )
        ])

        detail = render_position_detail(
            state.snapshot, group
        )

        if unavailable_reason:
            detail += "\n\n⚠️ " + unavailable_reason
        else:
            unavailable = [
                label for operation, label in (
                    ("set_tp", "Set TP"),
                    ("set_sl", "Set SL"),
                    ("close_position", "Close Positions"),
                )
                if operation not in capabilities
            ]

            if unavailable:
                detail += (
                    "\n\nUnavailable on this exchange: "
                    + ", ".join(unavailable)
                )

        return detail, InlineKeyboardMarkup(rows)

    def position_confirm_screen(self, state):
        group = state.selected_position

        state.position_token = secrets.token_hex(6)
        state.screen = "position_confirm"

        operation = state.position_operation
        action = OPERATIONS[operation]
        removal = (
            operation in {"set_tp", "set_sl"}
            and state.position_price == 0
        )
        if removal:
            action = "Remove TP" if operation == "set_tp" else "Remove SL"

        lines = [
            "⚠️ Confirm " + action,
            "",
            render_position_detail(
                state.snapshot, group
            ),
            "",
        ]

        if operation == "close_position":
            lines.append(
                "Close 100% of each listed position?"
            )
        elif removal:
            leg = "TP" if operation == "set_tp" else "SL"
            lines.extend([
                f"New {leg}: -",
                "",
                f"Remove {leg} from every listed account?",
            ])
        else:
            lines.extend([
                f"{action} price: "
                f"{state.position_price}",
                "",
                "Apply this absolute price to every "
                "listed account?",
            ])

        rows = [
            [
                self.button(
                    state,
                    "✅ Confirm " + action,
                    f"pconfirm:{state.position_token}",
                )
            ],
            [
                self.button(
                    state,
                    "« Back",
                    "positionback",
                )
            ],
        ]

        return (
            "\n".join(lines),
            InlineKeyboardMarkup(rows),
        )

    def position_price_screen(self, state):
        state.screen = "position_price"

        action = OPERATIONS[state.position_operation]

        text = (
            render_position_detail(
                state.snapshot,
                state.selected_position,
            )
            + f"\n\nEnter {action} price (0 to remove):"
        )

        return text, InlineKeyboardMarkup([
            [self.button(
                state, "« Back", "positionback"
            )]
        ])

    async def text(self, update, context, key):
        state = self.sessions.get(key)

        if (
            state is None
            or state.screen != "position_price"
            or state.selected_position is None
        ):
            return

        try:
            raw = (update.message.text or "").strip()

            if len(raw) > 40:
                raise ValueError("Price is too long.")

            price = parse_position_price(raw)

            if price != 0 and not -15 <= price.adjusted() <= 15:
                raise ValueError("Price is outside the supported range.")

        except ValueError as exc:
            await update.message.reply_text(
                f"⚠️ {exc} Enter the price again."
            )
            return

        state.position_price = price
        state.token = secrets.token_hex(6)

        text, keyboard = self.position_confirm_screen(state)

        await context.bot.edit_message_text(
            chat_id=update.message.chat_id,
            message_id=state.message_id,
            text=text,
            reply_markup=keyboard,
        )

        try:
            await update.message.delete()
        except Exception:
            pass

    def report_page(self, state, index):
        total = len(state.pages)
        rows = []

        if total > 1:
            navigation = []

            if index > 0:
                navigation.append(
                    self.button(
                        state, "« Previous",
                        f"report:{index - 1}"
                    )
                )

            if index + 1 < total:
                navigation.append(
                    self.button(
                        state, "Next »",
                        f"report:{index + 1}"
                    )
                )

            if navigation:
                rows.append(navigation)

        rows.extend([
            [self.button(state, "Refresh", "positions")],
            [self.button(state, "« Back", "actions")],
        ])

        text = state.pages[index]

        if total > 1:
            text += f"\n\nPage {index + 1}/{total}"

        return text, InlineKeyboardMarkup(rows)

    async def open(self, update, context, key):
        state = Session()

        state.exchanges = await asyncio.to_thread(
            lambda: discover_exchanges(get_futures_desk())
        )

        self.sessions[key] = state

        text, keyboard = self.exchange_menu(state)

        message = await update.message.reply_text(
            text,
            reply_markup=keyboard,
        )

        state.message_id = message.message_id

    async def callback(self, update, context, key):
        query = update.callback_query
        state = self.sessions.get(key)

        if (
            state is None
            or query.message.message_id != state.message_id
            or not query.data.startswith(
                f"exchange:{state.token}:"
            )
        ):
            await query.answer(
                "Inactive session. Open /exchange again.",
                show_alert=True,
            )
            return

        action = query.data.split(":", 2)[2]

        try:
            await query.answer()
        except Exception:
            pass

        state.token = secrets.token_hex(6)

        if action in {
            "exit", "exchanges", "actions",
            "balance", "positions", "manage", "cancel"
        } or action.startswith("select:"):
            state.selected_group = None
            state.confirmation = None
            state.confirmation_token = ""
            state.screen = action
            state.selected_position = None
            state.position_confirmation = None
            state.position_operation = ""
            state.position_price = None
            state.position_token = ""

        if action == "exit":
            self.reset(key)
            await query.edit_message_text(
                "Exchange management closed."
            )
            return

        if action == "exchanges":
            state.exchange = ""
            state.accounts = []
            text, keyboard = self.exchange_menu(state)

        elif action.startswith("select:"):
            index = action.split(":", 1)[1]

            if (
                not index.isdecimal()
                or int(index) >= len(state.exchanges)
            ):
                return

            state.exchange = state.exchanges[int(index)]

            state.accounts = await asyncio.to_thread(
                lambda: discover_accounts(
                    get_futures_desk(),
                    state.exchange,
                )
            )

            text, keyboard = self.action_menu(state)

        elif action == "actions":
            text, keyboard = self.action_menu(state)

        elif action == "balance" and state.accounts:
            totals, rows, failures = await asyncio.to_thread(
                lambda: collect_balances(
                    get_futures_desk(),
                    state.exchange,
                    state.accounts,
                )
            )

            text = render_balances(
                state.exchange,
                state.accounts,
                totals,
                rows,
                failures,
            )

            keyboard = InlineKeyboardMarkup([
                [self.button(state, "Refresh", "balance")],
                [self.button(state, "« Back", "actions")],
            ])

        elif action == "positions" and state.accounts:
            state.snapshot = await asyncio.to_thread(
                lambda: collect_positions_orders(
                    get_futures_desk(),
                    state.exchange,
                    state.accounts,
                )
            )

            report = render_positions_orders(state.snapshot)

            state.pages = []
            page = ""

            for line in report.splitlines():
                while len(line) > 3000:
                    if page:
                        state.pages.append(page)
                        page = ""
                    state.pages.append(line[:3000])
                    line = line[3000:]

                if len(page) + len(line) + 1 > 3000:
                    state.pages.append(page)
                    page = ""

                page += line + "\n"

            if page:
                state.pages.append(page.rstrip())

            text, keyboard = self.report_page(state, 0)

        elif action.startswith("report:") and state.pages:
            index = action.split(":", 1)[1]

            if (
                not index.isdecimal()
                or int(index) >= len(state.pages)
            ):
                return

            text, keyboard = self.report_page(
                state, int(index)
            )

        elif action == "cancel" and state.accounts:
            state.snapshot = await asyncio.to_thread(
                lambda: collect_positions_orders(
                    get_futures_desk(),
                    state.exchange,
                    state.accounts,
                )
            )

            text, keyboard = self.cancel_menu(state)

        elif (
            action.startswith("cancelpage:")
            and state.screen in {
                "cancel_list", "cancel_confirm"
            }
            and state.snapshot is not None
        ):
            page = action.split(":", 1)[1]

            if not page.isdecimal():
                return

            text, keyboard = self.cancel_menu(
                state, int(page)
            )

        elif (
            action.startswith("group:")
            and state.screen == "cancel_list"
            and state.snapshot is not None
        ):
            index = action.split(":", 1)[1]

            if (
                not index.isdecimal()
                or int(index) >= len(state.snapshot.orders)
            ):
                return

            text, keyboard = self.cancel_confirmation(
                state, int(index)
            )

        elif action.startswith("confirm:"):
            token = action.split(":", 1)[1]

            if (
                state.screen != "cancel_confirm"
                or not state.confirmation_token
                or token != state.confirmation_token
            ):
                return

            state.confirmation_token = ""
            state.screen = "cancel_result"

            selected = state.selected_group
            confirmation = state.confirmation

            state.selected_group = None
            state.confirmation = None

            text = await _run_exchange_management_progress(
                query,
                execute_group_cancellation,
                (
                    get_futures_desk(),
                    state.exchange,
                    list(state.accounts),
                    selected,
                    confirmation,
                ),
                state.exchange,
                selected,
                "Cancelling Orders",
            )

            keyboard = InlineKeyboardMarkup([
                [self.button(state, "« Back", "cancel")]
            ])

        elif action == "manage" and state.accounts:
            state.snapshot = await asyncio.to_thread(
                lambda: collect_positions_orders(
                    get_futures_desk(),
                    state.exchange,
                    state.accounts,
                )
            )

            text, keyboard = self.management_menu(state)

        elif (
            action.startswith("managepage:")
            and state.screen in {
                "manage_list", "position_detail"
            }
            and state.snapshot is not None
        ):
            page = action.split(":", 1)[1]

            if not page.isdecimal():
                return

            text, keyboard = self.management_menu(
                state, int(page)
            )

        elif (
            action.startswith("position:")
            and state.screen == "manage_list"
            and state.snapshot is not None
        ):
            index = action.split(":", 1)[1]

            if (
                not index.isdecimal()
                or int(index) >= len(state.snapshot.positions)
            ):
                return

            text, keyboard = self.position_detail(
                state, int(index)
            )

        elif (
            action in {"settp", "setsl", "closepositions"}
            and state.screen == "position_detail"
            and state.selected_position is not None
        ):
            operation = {
                "settp": "set_tp",
                "setsl": "set_sl",
                "closepositions": "close_position",
            }[action]

            state.position_operation = operation
            state.position_price = None
            state.position_token = ""

            try:
                validate_group(
                    state.snapshot,
                    state.selected_position,
                )

                if operation not in get_futures_desk().capabilities(
                    state.exchange
                ):
                    raise ValueError(
                        "Operation unavailable."
                    )

            except Exception:
                text = "⚠️ Position operation unavailable."
                keyboard = InlineKeyboardMarkup([
                    [self.button(
                        state, "« Back", "manage"
                    )]
                ])

            else:
                if operation == "close_position":
                    text, keyboard = self.position_confirm_screen(
                        state
                    )
                else:
                    text, keyboard = self.position_price_screen(
                        state
                    )

        elif (
            action == "positionback"
            and state.screen in {
                "position_price",
                "position_confirm",
            }
            and state.selected_position is not None
        ):
            index = state.snapshot.positions.index(
                state.selected_position
            )

            text, keyboard = self.position_detail(
                state, index
            )

        elif action.startswith("pconfirm:"):
            token = action.split(":", 1)[1]

            if (
                state.screen != "position_confirm"
                or not state.position_token
                or token != state.position_token
                or state.selected_position is None
            ):
                return

            selected = state.selected_position
            confirmation = state.position_confirmation
            operation = state.position_operation
            price = state.position_price

            state.position_token = ""
            state.position_confirmation = None
            state.selected_position = None
            state.position_operation = ""
            state.position_price = None
            state.screen = "position_result"

            text = await _run_exchange_management_progress(
                query,
                execute_position_operation,
                (
                    get_futures_desk(),
                    state.exchange,
                    list(state.accounts),
                    selected,
                    confirmation,
                    operation,
                    price,
                ),
                state.exchange,
                selected,
                (
                    "Closing Positions"
                    if operation == "close_position"
                    else "Updating Protection"
                ),
            )

            keyboard = InlineKeyboardMarkup([
                [self.button(
                    state, "Refresh Positions", "manage"
                )],
                [self.button(
                    state, "« Back", "actions"
                )],
            ])

        else:
            return

        await query.edit_message_text(
            text,
            reply_markup=keyboard,
        )


class _ExchangeManagementProgress:
    """Thread-safe observer with no Telegram I/O in the worker."""

    STATUS = {
        "pending": "⏳ Waiting",
        "checking": "🔍 Checking",
        "ready": "✓ Initial check passed",
        "check_failed": "⚠️ Initial read unavailable",
        "revalidating": "🔍 Revalidating",
        "closing": "🔄 Closing...",
        "cancelling": "🔄 Cancelling...",
        "verifying": "🔍 Verifying...",
        "applying": "🔄 Applying TP/SL...",
        "write_returned": "⏳ Write returned; awaiting verification",
        "verification_returned": "🔍 Verification read returned",
        "failed": "❌ Failed",
        "done": "✅ Done — verified",
        "skipped": "⏭️ Skipped",
        "unverified": "⚠️ Unverified",
        "not_attempted": "⏹️ Not attempted",
    }

    TERMINAL = {
        "done", "skipped", "unverified", "failed"
    }

    ACTIVE = {
        "checking",
        "revalidating",
        "closing",
        "cancelling",
        "verifying",
        "applying",
    }

    def __init__(self, exchange, selected, title):
        import threading
        import time

        from .exchange_aggregates import account_name

        self.lock = threading.Lock()
        self.started = time.monotonic()

        self.exchange = str(exchange)
        self.symbol = str(
            getattr(selected, "symbol", "") or ""
        )

        self.title = title

        self.accounts = list(
            getattr(selected, "accounts", []) or []
        )

        self.labels = {
            account: account_name(account)[:100]
            for account in self.accounts
        }

        self.states = {
            account: "pending"
            for account in self.accounts
        }

        self.stage = "waiting_lock"

    def __call__(self, account, phase):
        with self.lock:
            if account is None:
                self.stage = phase
                return

            if (
                account in self.states
                and phase in self.STATUS
            ):
                self.states[account] = phase

                if phase in {
                    "revalidating",
                    "closing",
                    "cancelling",
                    "verifying",
                    "applying",
                }:
                    self.stage = "processing"

    def render(self):
        import time

        with self.lock:
            states = dict(self.states)
            stage = self.stage

        total = len(self.accounts)

        processed = sum(
            state in self.TERMINAL
            for state in states.values()
        )

        verified = sum(
            state == "done"
            for state in states.values()
        )

        pct = (
            int(100 * processed / total)
            if total else 0
        )

        filled = pct // 10
        bar = "█" * filled + "░" * (10 - filled)

        # Heartbeat every five seconds, even during a slow API call.
        elapsed = int(
            (time.monotonic() - self.started) // 5
        ) * 5

        minutes, seconds = divmod(elapsed, 60)

        stage_text = {
            "waiting_lock": "Waiting for execution coordinator",
            "initial_check": "Checking confirmed accounts",
            "processing": "Processing accounts",
            "protection_preparation": "Preparing protection plan",
            "protection_execution": "Executing protection job",
        }.get(stage, "Processing")

        lines = [
            self.title,
            "",
            f"Exchange: {self.exchange}",
            f"Instrument: {self.symbol}",
            "",
            f"{bar} {pct}%",
            f"Processed: {processed}/{total}",
            f"Verified: {verified}/{total}",
            f"Elapsed: {minutes:02d}:{seconds:02d}",
            "",
            stage_text,
            "",
        ]

        visible = list(self.accounts)

        # Keep the active account visible for large account lists.
        if len(visible) > 40:
            active = [
                account for account in visible
                if states[account] in self.ACTIVE
            ]

            visible = (
                active
                + [
                    account for account in visible
                    if account not in active
                ]
            )[:40]

        shown = 0

        for account in visible:
            line = (
                f"{self.labels[account]}: "
                f"{self.STATUS[states[account]]}"
            )

            if sum(len(x) + 1 for x in lines) + len(line) > 3500:
                break

            lines.append(line)
            shown += 1

        omitted = total - shown

        if omitted > 0:
            lines.append(f"... {omitted} more accounts")

        return "\n".join(lines)


async def _run_exchange_management_progress(
    query, execute, args, exchange, selected, title
):
    """Run the existing operation while editing one progress message."""
    observer = _ExchangeManagementProgress(
        exchange, selected, title
    )

    loop = asyncio.get_running_loop()

    worker = asyncio.create_task(
        asyncio.to_thread(
            execute,
            *args,
            progress=observer,
        )
    )

    last_text = None
    next_edit = 0.0
    final_not_before = 0.0

    while not worker.done():

        if loop.time() >= next_edit:

            text = observer.render()

            if text != last_text:
                try:
                    await query.edit_message_text(
                        text=text,
                        reply_markup=None,
                    )

                    last_text = text
                    next_edit = loop.time() + 2.5
                    final_not_before = loop.time() + 1.0

                except Exception as exc:
                    # Telegram errors must not affect exchange execution.
                    retry = getattr(exc, "retry_after", None)

                    try:
                        if hasattr(retry, "total_seconds"):
                            retry = retry.total_seconds()

                        delay = max(
                            2.5, float(retry)
                        ) if retry is not None else 5.0

                    except (ValueError, TypeError):
                        delay = 5.0

                    next_edit = loop.time() + delay

                    if retry is not None:
                        final_not_before = next_edit

            else:
                next_edit = loop.time() + 0.5

        if not worker.done():
            await asyncio.wait(
                {worker}, timeout=0.5
            )

    result = await worker

    # No progress edits remain pending when the final result is shown.
    delay = final_not_before - loop.time()

    if delay > 0:
        await asyncio.sleep(delay)

    return result


EXCHANGE = ExchangeWizard()
