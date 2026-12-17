import argparse
import math
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from typing import Any

import requests
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils import constants
from hyperliquid.utils.types import Cloid

ROOT_DIR = Path(__file__).resolve().parent.parent
MAINNET_URL = constants.MAINNET_API_URL
TESTNET_URL = constants.TESTNET_API_URL


def _load_dotenv_local(dotenv_path: Path) -> None:
    if not dotenv_path.exists():
        return
    for raw in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def sym_to_coin(symbol: str) -> str:
    s = symbol.strip().upper()
    return s[:-4] if s.endswith("USDT") else s


def new_cloid() -> Cloid:
    return Cloid.from_str("0x" + secrets.token_hex(16))


def hl_round_price(price: float, sz_decimals: int, is_spot: bool = False) -> float:
    """Hyperliquid precision rule: <= 5 significant figures and <= (6 - szDecimals) decimals for perps."""
    if price <= 0 or not math.isfinite(price):
        raise ValueError(f"Invalid Hyperliquid price: {price}")
    max_dec = max(0, (8 if is_spot else 6) - int(sz_decimals))
    if price >= 100_000:
        return float(round(price))
    sig5 = float(f"{price:.5g}")
    return round(sig5, max_dec)


def hl_floor_size(size: float, sz_decimals: int) -> float:
    """Always floor-truncate order size to szDecimals (never round up blindly)."""
    if size <= 0 or not math.isfinite(size):
        return 0.0
    d = Decimal(str(size))
    quant = Decimal("1") if sz_decimals <= 0 else Decimal("1e-" + str(sz_decimals))
    return float(d.quantize(quant, rounding=ROUND_DOWN))


def compute_safe_order_size(
    target_notional: float,
    max_notional: float,
    price: float,
    sz_decimals: int,
    min_order_usd: float = 10.0,
) -> tuple[float, float]:
    """
    Calculates a Hyperliquid-valid lot size honoring szDecimals AND the $10 minimum notional.
    If floor truncation dips slightly under $10.05, bumps by +1 lot step ONLY if <= max_notional.
    Returns (size, actual_notional) or (0.0, 0.0) if unaffordable.
    """
    if price <= 0 or target_notional <= 0 or max_notional < min_order_usd:
        return 0.0, 0.0

    capped = min(target_notional, max_notional)
    sz = hl_floor_size(capped / price, sz_decimals)
    notional = sz * price

    if notional < (min_order_usd + 0.05):
        step = 10.0 ** (-int(sz_decimals))
        sz_bump = round(sz + step, int(sz_decimals))
        not_bump = sz_bump * price
        if not_bump >= min_order_usd and not_bump <= max_notional:
            return sz_bump, not_bump
        if notional >= min_order_usd:
            return sz, notional
        return 0.0, 0.0

    return sz, notional


def _extract_order_status(resp: dict[str, Any], idx: int = 0) -> tuple[str, dict[str, Any]]:
    """Normalizes Hyperliquid /exchange order responses into ('resting'|'filled'|'waiting'|'error', detail)."""
    if not isinstance(resp, dict):
        return "error", {"error": f"Unexpected response type: {type(resp).__name__}"}
    if resp.get("status") != "ok":
        return "error", {"error": str(resp.get("response", resp))}
    statuses = resp.get("response", {}).get("data", {}).get("statuses", [])
    if not isinstance(statuses, list) or idx >= len(statuses):
        return "error", {"error": f"Missing status[{idx}] in response"}
    st = statuses[idx]
    if isinstance(st, str):
        return "waiting", {"state": st}
    if not isinstance(st, dict):
        return "error", {"error": str(st)}
    if "error" in st:
        return "error", {"error": str(st["error"])}
    if "filled" in st:
        return "filled", st["filled"]
    if "resting" in st:
        return "resting", st["resting"]
    return "waiting", st


@dataclass
class AccountSnapshot:
    network: str
    account_mode: str
    equity_usd: float
    available_usd: float
    margin_used_usd: float
    unrealized_pnl_usd: float
    positions: dict[str, dict[str, Any]]
    open_orders: list[dict[str, Any]]


@dataclass
class AgentHealth:
    ok: bool
    agent_address: str
    linked_user: str
    role: str
    agent_name: str
    days_remaining: float | None
    message: str


class HyperliquidExecutor:
    """
    Trade-only Hyperliquid execution adapter for V5 30m Perps.
    Enforces trade-only API wallet separation, Isolated 2x leverage, Unified Account reads,
    atomic Alo + Hard SL placement, and zero-gap SL upgrades.
    """

    def __init__(
        self,
        mode: str = "PAPER",
        account_address: str = "",
        api_private_key: str = "",
    ) -> None:
        self.mode = mode.strip().upper()
        if self.mode not in ("PAPER", "TESTNET", "LIVE"):
            raise ValueError(f"Unsupported HL_EXECUTION_MODE: {self.mode}")

        self.base_url = TESTNET_URL if self.mode == "TESTNET" else MAINNET_URL
        self.account_address = account_address.strip()
        self._api_key = api_private_key.strip()

        self.info = Info(self.base_url, skip_ws=True)
        self.wallet = None
        self.exchange: Exchange | None = None
        self._meta_cache: dict[str, dict[str, Any]] | None = None

        if self._api_key:
            key = self._api_key if self._api_key.startswith("0x") else ("0x" + self._api_key)
            self.wallet = Account.from_key(key)
            if not self.account_address:
                raise ValueError("HYPERLIQUID_ACCOUNT_ADDRESS (main MetaMask 0x...) is required.")
            # Poka-Yoke guardrail: never allow the main wallet private key to run as an API bot key
            if self.wallet.address.lower() == self.account_address.lower():
                raise RuntimeError(
                    "SAFETY BLOCK: Private key matches HYPERLIQUID_ACCOUNT_ADDRESS. "
                    "Never put your main MetaMask private key in the bot — use a trade-only API wallet from app.hyperliquid.xyz/API."
                )
            if self.mode in ("TESTNET", "LIVE"):
                self.exchange = Exchange(
                    self.wallet,
                    self.base_url,
                    account_address=self.account_address,
                )

    @property
    def can_trade(self) -> bool:
        return self.mode in ("TESTNET", "LIVE") and self.exchange is not None

    def _post_info(self, payload: dict[str, Any]) -> Any:
        resp = requests.post(f"{self.base_url}/info", json=payload, timeout=12)
        resp.raise_for_status()
        return resp.json()

    def get_coin_meta(self, refresh: bool = False) -> dict[str, dict[str, Any]]:
        if self._meta_cache is not None and not refresh:
            return self._meta_cache
        meta = self.info.meta()
        out: dict[str, dict[str, Any]] = {}
        for item in meta.get("universe", []):
            name = str(item.get("name", "")).upper()
            if name:
                out[name] = {
                    "szDecimals": int(item.get("szDecimals", 0)),
                    "maxLeverage": int(item.get("maxLeverage", 1)),
                }
        self._meta_cache = out
        return out

    def get_all_mids(self) -> dict[str, float]:
        raw = self.info.all_mids()
        mids: dict[str, float] = {}
        for k, v in raw.items():
            try:
                px = float(v)
                if math.isfinite(px) and px > 0:
                    mids[str(k).upper()] = px
            except (TypeError, ValueError):
                continue
        return mids

    def verify_agent_health(self) -> AgentHealth:
        """Confirms the API wallet is an active trade-only agent for account_address and checks expiry."""
        if self.wallet is None:
            return AgentHealth(
                ok=False,
                agent_address="",
                linked_user=self.account_address,
                role="none",
                agent_name="",
                days_remaining=None,
                message="HYPERLIQUID_API_PRIVATE_KEY not configured (read-only).",
            )

        agent_addr = self.wallet.address
        role_resp = self._post_info({"type": "userRole", "user": agent_addr})
        role = str(role_resp.get("role", "unknown")) if isinstance(role_resp, dict) else "unknown"
        linked = (
            str(role_resp.get("data", {}).get("user", ""))
            if isinstance(role_resp, dict) and isinstance(role_resp.get("data"), dict)
            else ""
        )

        if role != "agent":
            return AgentHealth(
                ok=False,
                agent_address=agent_addr,
                linked_user=linked,
                role=role,
                agent_name="",
                days_remaining=None,
                message=f"API wallet role is '{role}' (expected 'agent'). Authorize it at app.hyperliquid.xyz/API.",
            )

        if linked.lower() != self.account_address.lower():
            return AgentHealth(
                ok=False,
                agent_address=agent_addr,
                linked_user=linked,
                role=role,
                agent_name="",
                days_remaining=None,
                message=f"API wallet belongs to {linked}, not HYPERLIQUID_ACCOUNT_ADDRESS ({self.account_address}).",
            )

        days_rem: float | None = None
        agent_name = "unnamed"
        try:
            agents = self._post_info({"type": "extraAgents", "user": self.account_address})
            if isinstance(agents, list):
                now_ms = int(time.time() * 1000)
                for a in agents:
                    if str(a.get("address", "")).lower() == agent_addr.lower():
                        agent_name = str(a.get("name", "unnamed")) or "unnamed"
                        valid_until = int(a.get("validUntil", 0))
                        if valid_until > 0:
                            days_rem = round((valid_until - now_ms) / 86_400_000.0, 1)
                        break
        except Exception:
            pass

        if days_rem is not None and days_rem <= 0:
            return AgentHealth(
                ok=False,
                agent_address=agent_addr,
                linked_user=linked,
                role=role,
                agent_name=agent_name,
                days_remaining=days_rem,
                message=f"API wallet '{agent_name}' EXPIRED. Generate a fresh one at app.hyperliquid.xyz/API.",
            )

        msg = f"Authorized agent '{agent_name}'"
        if days_rem is not None:
            msg += f" ({days_rem:.1f} days remaining)"
        return AgentHealth(
            ok=True,
            agent_address=agent_addr,
            linked_user=linked,
            role=role,
            agent_name=agent_name,
            days_remaining=days_rem,
            message=msg,
        )

    def get_account_snapshot(self) -> AccountSnapshot:
        """
        Reads real Hyperliquid balances, open perp positions, and open orders.
        Supports both Unified Account (spotClearinghouseState USDC) and Standard Perps accounts.
        """
        if not self.account_address:
            raise ValueError("HYPERLIQUID_ACCOUNT_ADDRESS is not set.")

        perp_state = self.info.user_state(self.account_address)
        spot_state = self.info.spot_user_state(self.account_address)
        open_orders = self.info.frontend_open_orders(self.account_address) or []

        account_mode = "standard"
        try:
            abstr = self._post_info({"type": "userAbstraction", "user": self.account_address})
            if isinstance(abstr, str) and abstr:
                account_mode = abstr
            elif isinstance(abstr, dict) and abstr.get("userAbstraction"):
                account_mode = str(abstr["userAbstraction"])
        except Exception:
            pass

        # Parse active perp positions
        positions: dict[str, dict[str, Any]] = {}
        total_upnl = 0.0
        total_margin_used = 0.0
        for item in perp_state.get("assetPositions", []):
            pos = item.get("position", {})
            szi = float(pos.get("szi", 0.0))
            if abs(szi) < 1e-12:
                continue
            coin = str(pos.get("coin", "")).upper()
            upnl = float(pos.get("unrealizedPnl", 0.0))
            margin_used = float(pos.get("marginUsed", 0.0))
            lev_info = pos.get("leverage", {})
            total_upnl += upnl
            total_margin_used += margin_used
            positions[coin] = {
                "coin": coin,
                "side": "LONG" if szi > 0 else "SHORT",
                "szi": szi,
                "abs_sz": abs(szi),
                "entry_px": float(pos.get("entryPx", 0.0) or 0.0),
                "position_value": float(pos.get("positionValue", 0.0) or 0.0),
                "unrealized_pnl": upnl,
                "margin_used": margin_used,
                "liq_px": float(pos.get("liquidationPx") or 0.0),
                "leverage_type": str(lev_info.get("type", "unknown")),
                "leverage_val": int(lev_info.get("value", 0) or 0),
            }

        # Parse perp & spot USDC balances
        ms = perp_state.get("marginSummary", {})
        perp_eq = float(ms.get("accountValue", 0.0) or 0.0)
        perp_avail = float(perp_state.get("withdrawable", 0.0) or 0.0)

        spot_usdc_total = 0.0
        spot_usdc_hold = 0.0
        for bal in spot_state.get("balances", []):
            if str(bal.get("coin", "")).upper() == "USDC":
                spot_usdc_total = float(bal.get("total", 0.0) or 0.0)
                spot_usdc_hold = float(bal.get("hold", 0.0) or 0.0)
                break

        is_unified = "unified" in account_mode.lower() or (perp_eq <= 0.01 and spot_usdc_total > 0.01)
        if is_unified:
            account_mode = "unifiedAccount"
            # In Unified mode, Spot USDC backs Perps; subtract margin locked + spot order holds
            equity_usd = spot_usdc_total + total_upnl
            avail_from_spot = max(0.0, spot_usdc_total - spot_usdc_hold - total_margin_used)
            # Use tokenToAvailableAfterMaintenance[0] (USDC token index 0) when Hyperliquid provides it
            t2a = spot_state.get("tokenToAvailableAfterMaintenance")
            if isinstance(t2a, list):
                for pair in t2a:
                    if isinstance(pair, list) and len(pair) == 2 and int(pair[0]) == 0:
                        avail_from_spot = min(avail_from_spot, max(0.0, float(pair[1])))
                        break
            available_usd = avail_from_spot
        else:
            equity_usd = perp_eq
            available_usd = max(0.0, perp_avail)

        return AccountSnapshot(
            network=self.mode,
            account_mode=account_mode,
            equity_usd=round(equity_usd, 4),
            available_usd=round(available_usd, 4),
            margin_used_usd=round(total_margin_used, 4),
            unrealized_pnl_usd=round(total_upnl, 4),
            positions=positions,
            open_orders=open_orders,
        )

    def ensure_isolated_leverage(self, symbol: str, leverage: int = 2) -> None:
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")
        coin = sym_to_coin(symbol)
        resp = self.exchange.update_leverage(int(leverage), coin, is_cross=False)
        if isinstance(resp, dict) and resp.get("status") != "ok":
            raise RuntimeError(f"update_leverage({coin}, {leverage}x isolated) failed: {resp}")

    def find_orders_for_coin(
        self,
        open_orders: list[dict[str, Any]],
        symbol: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Splits a coin's open orders into (entry_limit_orders, stop_loss_trigger_orders)."""
        coin = sym_to_coin(symbol)
        entries: list[dict[str, Any]] = []
        stops: list[dict[str, Any]] = []
        for o in open_orders:
            if str(o.get("coin", "")).upper() != coin:
                continue
            is_trig = bool(o.get("isTrigger", False))
            reduce_only = bool(o.get("reduceOnly", False))
            if is_trig or reduce_only:
                stops.append(o)
            else:
                entries.append(o)
        return entries, stops

    def place_maker_entry_with_stop(
        self,
        symbol: str,
        side: str,
        limit_px: float,
        stop_loss_px: float,
        target_notional: float,
        max_notional: float,
        leverage: int = 2,
        min_order_usd: float = 10.0,
    ) -> dict[str, Any]:
        """
        Atomically places a Post-Only (Alo) Maker Limit entry with an attached native Hard Stop-Loss
        using Hyperliquid grouping='normalTpsl' (Isolated margin enforced first).
        """
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")

        coin = sym_to_coin(symbol)
        meta = self.get_coin_meta()
        if coin not in meta:
            raise RuntimeError(f"{coin} not found in Hyperliquid perp metadata.")
        sz_dec = meta[coin]["szDecimals"]

        is_long = side.upper() == "LONG"
        r_entry = hl_round_price(limit_px, sz_dec)
        r_sl_trig = hl_round_price(stop_loss_px, sz_dec)
        # Market-stop worst acceptable fill bound (5% beyond trigger so gaps still fill)
        sl_bound_raw = r_sl_trig * (0.95 if is_long else 1.05)
        r_sl_bound = hl_round_price(sl_bound_raw, sz_dec)

        sz, actual_notional = compute_safe_order_size(
            target_notional=target_notional,
            max_notional=max_notional,
            price=r_entry,
            sz_decimals=sz_dec,
            min_order_usd=min_order_usd,
        )
        if sz <= 0 or actual_notional < min_order_usd:
            return {
                "ok": False,
                "reason": f"Order size below ${min_order_usd:.0f} minimum or exceeds cap.",
                "sz": 0.0,
                "notional": 0.0,
            }

        self.ensure_isolated_leverage(coin, leverage=leverage)

        entry_cloid = new_cloid()
        sl_cloid = new_cloid()
        order_requests = [
            {
                "coin": coin,
                "is_buy": is_long,
                "sz": sz,
                "limit_px": r_entry,
                "order_type": {"limit": {"tif": "Alo"}},
                "reduce_only": False,
                "cloid": entry_cloid,
            },
            {
                "coin": coin,
                "is_buy": not is_long,
                "sz": sz,
                "limit_px": r_sl_bound,
                "order_type": {
                    "trigger": {
                        "triggerPx": r_sl_trig,
                        "isMarket": True,
                        "tpsl": "sl",
                    }
                },
                "reduce_only": True,
                "cloid": sl_cloid,
            },
        ]

        resp = self.exchange.bulk_orders(order_requests, grouping="normalTpsl")
        entry_kind, entry_det = _extract_order_status(resp, 0)
        sl_kind, sl_det = _extract_order_status(resp, 1)

        if entry_kind == "error":
            return {
                "ok": False,
                "reason": entry_det.get("error", "Entry rejected"),
                "coin": coin,
                "sz": sz,
                "entry_px": r_entry,
                "stop_px": r_sl_trig,
                "notional": round(actual_notional, 2),
                "raw": resp,
            }

        return {
            "ok": True,
            "coin": coin,
            "side": "LONG" if is_long else "SHORT",
            "status": entry_kind,
            "oid": entry_det.get("oid"),
            "cloid": entry_cloid.to_raw(),
            "sl_status": sl_kind,
            "sz": sz,
            "entry_px": float(entry_det.get("avgPx", r_entry)),
            "stop_px": r_sl_trig,
            "notional": round(actual_notional, 2),
        }

    def place_ioc_entry_with_stop(
        self,
        symbol: str,
        side: str,
        cap_px: float,
        stop_loss_px: float,
        target_notional: float,
        max_notional: float,
        leverage: int = 2,
        min_order_usd: float = 10.0,
    ) -> dict[str, Any]:
        """
        Atomically places a Capped Taker IOC entry (bounded at cap_px) with an attached native Hard Stop-Loss
        using Hyperliquid grouping='normalTpsl' (Isolated margin enforced first). Never chases past cap_px.
        """
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")

        coin = sym_to_coin(symbol)
        meta = self.get_coin_meta()
        if coin not in meta:
            raise RuntimeError(f"{coin} not found in Hyperliquid perp metadata.")
        sz_dec = meta[coin]["szDecimals"]

        is_long = side.upper() == "LONG"
        r_entry = hl_round_price(cap_px, sz_dec)
        r_sl_trig = hl_round_price(stop_loss_px, sz_dec)
        sl_bound_raw = r_sl_trig * (0.95 if is_long else 1.05)
        r_sl_bound = hl_round_price(sl_bound_raw, sz_dec)

        sz, actual_notional = compute_safe_order_size(
            target_notional=target_notional,
            max_notional=max_notional,
            price=r_entry,
            sz_decimals=sz_dec,
            min_order_usd=min_order_usd,
        )
        if sz <= 0 or actual_notional < min_order_usd:
            return {
                "ok": False,
                "reason": f"Order size below ${min_order_usd:.0f} minimum or exceeds cap.",
                "sz": 0.0,
                "notional": 0.0,
            }

        self.ensure_isolated_leverage(coin, leverage=leverage)

        entry_cloid = new_cloid()
        sl_cloid = new_cloid()
        order_requests = [
            {
                "coin": coin,
                "is_buy": is_long,
                "sz": sz,
                "limit_px": r_entry,
                "order_type": {"limit": {"tif": "Ioc"}},
                "reduce_only": False,
                "cloid": entry_cloid,
            },
            {
                "coin": coin,
                "is_buy": not is_long,
                "sz": sz,
                "limit_px": r_sl_bound,
                "order_type": {
                    "trigger": {
                        "triggerPx": r_sl_trig,
                        "isMarket": True,
                        "tpsl": "sl",
                    }
                },
                "reduce_only": True,
                "cloid": sl_cloid,
            },
        ]

        resp = self.exchange.bulk_orders(order_requests, grouping="normalTpsl")
        entry_kind, entry_det = _extract_order_status(resp, 0)
        sl_kind, _ = _extract_order_status(resp, 1)

        if entry_kind != "filled":
            reason = entry_det.get("error", f"IOC unfilled ({entry_kind})")
            return {
                "ok": False,
                "reason": reason,
                "coin": coin,
                "sz": sz,
                "cap_px": r_entry,
                "entry_px": r_entry,
                "stop_px": r_sl_trig,
                "notional": round(actual_notional, 2),
                "raw": resp,
            }

        filled_sz = float(entry_det.get("totalSz", sz) or sz)
        avg_px = float(entry_det.get("avgPx", r_entry) or r_entry)
        filled_notional = filled_sz * avg_px

        return {
            "ok": True,
            "coin": coin,
            "side": "LONG" if is_long else "SHORT",
            "status": "filled",
            "oid": entry_det.get("oid"),
            "cloid": entry_cloid.to_raw(),
            "sl_status": sl_kind,
            "sz": filled_sz,
            "requested_sz": sz,
            "cap_px": r_entry,
            "entry_px": avg_px,
            "stop_px": r_sl_trig,
            "notional": round(filled_notional, 2),
        }

    def replace_stop_loss_zero_gap(
        self,
        symbol: str,
        side: str,
        position_sz: float,
        new_stop_px: float,
        existing_stop_orders: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """
        Zero-gap Stop-Loss replacement: places the NEW reduce-only trigger SL first, confirms it succeeded,
        and ONLY THEN cancels old SL trigger orders so the live position is never left unprotected.
        """
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")

        coin = sym_to_coin(symbol)
        meta = self.get_coin_meta()
        sz_dec = meta[coin]["szDecimals"]
        is_long = side.upper() == "LONG"

        r_trig = hl_round_price(new_stop_px, sz_dec)
        r_bound = hl_round_price(r_trig * (0.95 if is_long else 1.05), sz_dec)
        sz = hl_floor_size(abs(position_sz), sz_dec)
        if sz <= 0:
            return {"ok": False, "reason": "Position size rounded to 0."}

        resp = self.exchange.order(
            coin,
            not is_long,
            sz,
            r_bound,
            {"trigger": {"triggerPx": r_trig, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
            cloid=new_cloid(),
        )
        kind, det = _extract_order_status(resp, 0)
        if kind == "error":
            return {"ok": False, "reason": det.get("error", "New SL rejected"), "stop_px": r_trig}

        canceled = 0
        for old in existing_stop_orders:
            oid = old.get("oid")
            if oid is not None:
                try:
                    self.exchange.cancel(coin, int(oid))
                    canceled += 1
                except Exception:
                    pass

        return {
            "ok": True,
            "coin": coin,
            "new_stop_px": r_trig,
            "new_oid": det.get("oid"),
            "canceled_old": canceled,
        }

    def get_recent_closed_fills(self, symbol: str, since_ms: int) -> dict[str, Any] | None:
        """Fetches exact exchange-reported closedPnl, fees, and weighted exit price for a closed coin."""
        coin = sym_to_coin(symbol)
        try:
            fills = self.info.user_fills_by_time(self.account_address, max(0, int(since_ms) - 60_000))
        except Exception:
            return None
        if not isinstance(fills, list):
            return None
        matching = []
        for f in fills:
            if str(f.get("coin", "")).upper() != coin:
                continue
            t_ms = int(f.get("time", 0) or 0)
            if t_ms < int(since_ms):
                continue
            closed_pnl = float(f.get("closedPnl", 0.0) or 0.0)
            direction = str(f.get("dir", ""))
            if abs(closed_pnl) > 1e-12 or direction.lower().startswith("close"):
                matching.append(f)
        if not matching:
            return None
        total_sz = sum(float(f.get("sz", 0.0) or 0.0) for f in matching)
        total_not = sum(float(f.get("px", 0.0) or 0.0) * float(f.get("sz", 0.0) or 0.0) for f in matching)
        avg_px = (total_not / total_sz) if total_sz > 0 else float(matching[-1].get("px", 0.0) or 0.0)
        gross_pnl = sum(float(f.get("closedPnl", 0.0) or 0.0) for f in matching)
        fees = sum(float(f.get("fee", 0.0) or 0.0) for f in matching)
        last_ts = max(int(f.get("time", 0) or 0) for f in matching)
        return {
            "exit_px": avg_px,
            "gross_pnl": gross_pnl,
            "fees": fees,
            "net_pnl": gross_pnl - fees,
            "exit_time_ms": last_ts,
            "fill_count": len(matching),
        }

    def cancel_open_orders(self, symbol: str | None = None, open_orders: list[dict[str, Any]] | None = None) -> int:
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")
        orders = open_orders if open_orders is not None else (self.info.frontend_open_orders(self.account_address) or [])
        target_coin = sym_to_coin(symbol) if symbol else None
        canceled = 0
        for o in orders:
            coin = str(o.get("coin", "")).upper()
            if target_coin and coin != target_coin:
                continue
            oid = o.get("oid")
            if oid is not None:
                self.exchange.cancel(coin, int(oid))
                canceled += 1
        return canceled

    def cancel_entry_orders_only(self, open_orders: list[dict[str, Any]] | None = None) -> int:
        """Cancels resting entry limit orders while keeping active position Stop-Loss triggers untouched."""
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")
        orders = open_orders if open_orders is not None else (self.info.frontend_open_orders(self.account_address) or [])
        canceled = 0
        for o in orders:
            if bool(o.get("isTrigger", False)) or bool(o.get("reduceOnly", False)):
                continue
            coin = str(o.get("coin", "")).upper()
            oid = o.get("oid")
            if coin and oid is not None:
                self.exchange.cancel(coin, int(oid))
                canceled += 1
        return canceled

    def market_close_position(self, symbol: str, slippage: float = 0.02) -> dict[str, Any]:
        """Closes 100% of an open perp position via reduce-only IOC with bounded slippage and cancels leftover stops."""
        if not self.can_trade or self.exchange is None:
            raise RuntimeError("Executor is not in LIVE/TESTNET signing mode.")
        coin = sym_to_coin(symbol)
        resp = self.exchange.market_close(coin, slippage=slippage)
        kind, det = _extract_order_status(resp, 0)
        self.cancel_open_orders(symbol=coin)
        return {
            "ok": kind != "error",
            "coin": coin,
            "status": kind,
            "avg_px": float(det.get("avgPx", 0.0)) if isinstance(det, dict) and det.get("avgPx") else None,
            "sz": float(det.get("totalSz", 0.0)) if isinstance(det, dict) and det.get("totalSz") else None,
            "reason": det.get("error", "") if kind == "error" else "",
        }

    def emergency_flatten_all(self, close_positions: bool = True) -> dict[str, Any]:
        """HFE Emergency Kill-Switch: cancels all resting orders and optionally market-closes every open position."""
        snap = self.get_account_snapshot()
        canceled = self.cancel_open_orders(open_orders=snap.open_orders)
        closed: list[dict[str, Any]] = []
        if close_positions:
            for coin in list(snap.positions.keys()):
                closed.append(self.market_close_position(coin))
        return {"canceled_orders": canceled, "closed_positions": closed}


def _run_doctor(mode: str) -> None:
    """Clean, HFE read-only diagnostic dashboard for API Wallet & Unified Account verification."""
    _load_dotenv_local(ROOT_DIR / ".env")
    acct = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "").strip()
    key = os.environ.get("HYPERLIQUID_API_PRIVATE_KEY", "").strip()

    print("\n" + "=" * 64)
    print(f"  HYPERLIQUID V5 PRE-FLIGHT DOCTOR  |  MODE: {mode.upper()}")
    print("=" * 64)

    if not acct:
        print("  [FAIL] HYPERLIQUID_ACCOUNT_ADDRESS is not set in .env or environment.")
        print("         Set your main MetaMask public 0x... address and re-run.")
        return

    ex = HyperliquidExecutor(mode=mode, account_address=acct, api_private_key=key)
    health = ex.verify_agent_health()
    snap = ex.get_account_snapshot()
    meta = ex.get_coin_meta()
    mids = ex.get_all_mids()

    agent_tag = "[OK]  " if health.ok else "[WARN]"
    print(f"  Wallet   : {acct[:8]}...{acct[-6:]}  ({snap.account_mode})")
    print(f"  API Agent: {agent_tag} {health.message}")
    if health.agent_address:
        print(f"  Agent Id : {health.agent_address[:8]}...{health.agent_address[-6:]} (trade-only, zero withdrawal rights)")
    print("-" * 64)
    print(f"  Equity   : ${snap.equity_usd:,.2f}   |   Available : ${snap.available_usd:,.2f}")
    print(f"  Margin   : ${snap.margin_used_usd:,.2f}   |   Open uPnL : ${snap.unrealized_pnl_usd:+,.2f}")
    print(f"  Active   : {len(snap.positions)} open position(s), {len(snap.open_orders)} open order(s)")
    print("-" * 64)
    print("  V5 LIVE SIZING PREVIEW (2x Isolated, 65% Cap, 2.0% Risk @ 2.0% SL)")
    max_notional = min(snap.equity_usd * 0.65 * 2.0, snap.available_usd * 2.0 * 0.995)
    target_not = max((snap.equity_usd * 0.02) / 0.02, 10.0)
    print(f"  {'COIN':<6} | {'MID PRICE':>11} | {'szDec':>5} | {'ORDER SZ':>10} | {'NOTIONAL':>9} | STATUS")
    for coin in ("BTC", "ETH", "SOL", "XRP", "BNB"):
        if coin not in meta or coin not in mids:
            print(f"  {coin:<6} | {'N/A':>11} | {'-':>5} | {'-':>10} | {'-':>9} | MISSING")
            continue
        sz_d = meta[coin]["szDecimals"]
        rpx = hl_round_price(mids[coin], sz_d)
        sz, actual_not = compute_safe_order_size(target_not, max_notional, rpx, sz_d, 10.0)
        status = "READY" if sz > 0 else "LOW MARGIN"
        print(f"  {coin:<6} | ${rpx:>10,.4f} | {sz_d:>5} | {sz:>10.{sz_d}f} | ${actual_not:>8.2f} | {status}")
    print("=" * 64 + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Hyperliquid Trade-Only API Wallet Pre-Flight Doctor (Read-Only)")
    parser.add_argument("--doctor", action="store_true", help="Run read-only account, agent, and sizing health check.")
    parser.add_argument("--mode", default="LIVE", choices=["PAPER", "TESTNET", "LIVE"], help="Network to inspect.")
    args = parser.parse_args()
    if args.doctor:
        _run_doctor(args.mode)
    else:
        print("Run `python src/hl_executor.py --doctor --mode LIVE` for a read-only pre-flight check.")