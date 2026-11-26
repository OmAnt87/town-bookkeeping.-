import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from kalshi_signals.kalshi import KalshiWs, Market, Signer, parse_market, read_price
from kalshi_signals.ledger import Ledger
from kalshi_signals.engine import Signal
from kalshi_signals.spot import SpotBook, parse_coinbase, parse_kraken

REST_ROW = {
    "ticker": "KXBTC15M-26NOV261415-15", "open_time": "2026-11-26T19:00:00Z",
    "close_time": "2026-11-26T19:15:00Z", "floor_strike": 60416.55, "strike_type": "greater_or_equal",
    "status": "active", "result": "", "expiration_value": "",
    "yes_bid_dollars": "0.9920", "yes_ask_dollars": "0.9930", "yes_bid_size_fp": "1869.84", "yes_ask_size_fp": "1149.60",
}


def test_parse_rest_market():
    m = parse_market(REST_ROW, "BTC")
    assert m.strike == 60416.55 and m.yes_bid == 0.992 and m.yes_ask == 0.993
    assert m.close_time - m.open_time == 900
    assert m.yes_ask_size == 1149.6


def test_ws_ticker_cents_and_dollars():
    m = parse_market(REST_ROW, "BTC")
    hits = []
    ws = KalshiWs.__new__(KalshiWs)
    ws.markets, ws.on_update = {m.ticker: m}, lambda: hits.append(1)
    ws.handle({"type": "ticker", "msg": {"market_ticker": m.ticker, "yes_bid": 55, "yes_ask": 57}})
    assert (m.yes_bid, m.yes_ask) == (0.55, 0.57)
    ws.handle({"type": "ticker", "msg": {"market_ticker": m.ticker, "yes_bid_dollars": "0.6010"}})
    assert m.yes_bid == 0.601 and len(hits) == 2


def test_read_price_missing():
    assert read_price({}, "yes_bid") is None


def test_signer_produces_verifiable_pss_signature():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    h = Signer("kid", pem).headers("GET", "/trade-api/ws/v2", ts_ms=1700000000000)
    assert h["KALSHI-ACCESS-KEY"] == "kid" and h["KALSHI-ACCESS-TIMESTAMP"] == "1700000000000"
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), b"1700000000000GET/trade-api/ws/v2",
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())


def test_spot_parsers():
    assert parse_coinbase({"type": "ticker", "product_id": "ETH-USD", "best_bid": "10", "best_ask": "12"}) == ("ETH", 11.0)
    assert parse_kraken({"channel": "ticker", "data": [{"symbol": "BTC/USD", "bid": 1, "ask": 3}]}) == [("BTC", 2.0)]


def test_basis_learning_and_window_average():
    b = SpotBook(["BTC"])
    for s in range(1000, 1060):
        b.history["BTC"].append((s, 100.0))
    assert b.avg_between("BTC", 1000, 1060) == 100.0
    assert b.observe_brti_average("BTC", 100.5, 1000, 1060) == 0.5
    assert b.basis["BTC"] == 0.5
    assert b.avg_between("BTC", 2000, 2060) is None


def test_ledger_settles_paper_trades(tmp_path):
    led = Ledger(tmp_path)
    led.record_signal(Signal("T", "BTC", "yes", 0.40, 0.55, 0.13, 0.02, 10, 300, 100.5, 100.0))
    led.record_signal(Signal("T", "BTC", "no", 0.30, 0.45, 0.13, 0.02, 10, 200, 100.5, 100.0))
    rows = led.settle("T", "BTC", 0, 100.0, 100.4, "yes")
    assert [r["pnl"] for r in rows] == [0.58, -0.32]
    assert "2 trades" in led.summary()
    assert (tmp_path / "paper_trades.csv").read_text().count("\n") == 3


def test_ledger_reloads_unsettled_signals(tmp_path):
    led = Ledger(tmp_path)
    led.record_signal(Signal("A", "BTC", "yes", 0.40, 0.55, 0.13, 0.02, 10, 300, 100.5, 100.0, ts=1.0))
    led.record_signal(Signal("B", "ETH", "no", 0.30, 0.45, 0.13, 0.02, None, 200, 100.5, 100.0, ts=2.0))
    led.settle("A", "BTC", 0, 100.0, 100.4, "yes")
    again = Ledger(tmp_path)
    assert list(again.open) == ["B"] and again.open["B"][0].price == 0.30
