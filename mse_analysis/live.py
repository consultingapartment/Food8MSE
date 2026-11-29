"""МХБ-ийн нээлттэй өгөгдлийн сайт (open.mse.mn)-аас арилжааны мэдээллийг татна.

Хаяг: `https://open.mse.mn/securities/{id}/tab/tradeinfo` — "Арилжааны мэдээлэл" дэд таб.
Хуудсан дээр олон өдрийн түүхийн хүснэгт байвал бүх дутуу өдрийг нөхөж авна; зөвхөн сүүлийн өдрийн
хураангуй (2 баганатай) хүснэгт байвал хамгийн сүүлийн арилжааны өдрийн хаалтын ханшийг авч түүхтэй нэгтгэнэ.
"""
from __future__ import annotations

import csv
import logging
import re
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

from mse_financials.client import Client

from .config import TICKERS
from .prices import Bar, read_csv, write_csv

log = logging.getLogger("mse_analysis.live")

BASE = "https://open.mse.mn"
#: Тикер -> open.mse.mn дахь үнэт цаасны дугаар
SECURITY_IDS = {"APU": 90, "TUM": 549, "TCK": 22, "SUU": 135, "MFC": 551, "GAZR": 565, "MMX": 208, "MGLA": 572}
_DATE = re.compile(r"^(\d{4})[./-](\d{1,2})[./-](\d{1,2})")


def url_for(ticker: str, today: Optional[date] = None, days: int = 60) -> str:
    u = f"{BASE}/securities/{SECURITY_IDS[ticker]}/tab/tradeinfo"
    if today:
        u += f"?startDate={(today - timedelta(days=days)).isoformat()}&endDate={today.isoformat()}"
    return u


class _Rows(HTMLParser):
    """HTML-ийн <tr> бүрийн <td>/<th> нүднүүдийн текстийг цуглуулна."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: Optional[list[str]] = None
        self._cell: Optional[list[str]] = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None and self._row is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None


def _num(s: str) -> Optional[float]:
    s = s.replace(",", "").replace("\xa0", "").replace(" ", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _parse_date(s: str, today: date) -> Optional[date]:
    m = _DATE.match(s.strip())
    if not m:
        return None
    try:
        d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None
    return d if d <= today else None


def _find(info: dict[str, float], *keys: str, skip: tuple[str, ...] = ("өмнөх",)) -> Optional[float]:
    """Түлхүүрийн дарааллын дагуу (эхнийх нь өндөр давуу эрхтэй) тохирох утгыг олно."""
    for x in keys:
        for k, v in info.items():
            if x in k and not any(s in k for s in skip):
                return v
    return None


def _parse_table_rows(rows: list[list[str]], today: date) -> dict[date, Bar]:
    """Олон өдрийн арилжааны түүхийн хүснэгт (толгойд Огноо + Хаалт байвал) бүх мөрийг задлана."""
    out: dict[date, Bar] = {}
    col_map: Optional[dict[str, int]] = None
    for cells in rows:
        lows = [c.strip().lower() for c in cells]
        if len(cells) >= 3 and any("огноо" in c or c == "date" for c in lows) and any("хаалт" in c or "close" in c for c in lows):
            col_map = {}
            for idx, h in enumerate(lows):
                if "огноо" in h or h == "date":
                    col_map.setdefault("day", idx)
                elif "хаалт" in h or "close" in h:
                    if "өмнөх" not in h:
                        col_map.setdefault("close", idx)
                elif "нээлт" in h or "open" in h:
                    col_map.setdefault("open", idx)
                elif "дээд" in h or "high" in h:
                    col_map.setdefault("high", idx)
                elif "доод" in h or "low" in h:
                    col_map.setdefault("low", idx)
                elif any(w in h for w in ("тоо ширхэг", "ширхэг", "арилжаалагдсан", "тоо хэмжээ", "volume", "qty")):
                    if "хэлцл" not in h:
                        col_map.setdefault("qty", idx)
                elif any(w in h for w in ("үнийн дүн", "арилжааны дүн", "дүн", "value")):
                    col_map.setdefault("value", idx)
            continue
        if not col_map or "day" not in col_map or "close" not in col_map:
            continue
        if max(col_map["day"], col_map["close"]) >= len(cells):
            continue
        d = _parse_date(cells[col_map["day"]], today)
        cl = _num(cells[col_map["close"]])
        if d is None or cl is None or cl <= 0:
            continue
        get_n = lambda k: _num(cells[col_map[k]]) if k in col_map and col_map[k] < len(cells) else None  # noqa: E731
        op = get_n("open") or cl
        hi = get_n("high") or max(op, cl)
        lo = get_n("low") or min(op, cl)
        qty = get_n("qty") or 0.0
        val = get_n("value") or 0.0
        out[d] = Bar(day=d, open=op, high=max(hi, op, cl), low=min(lo, op, cl), close=cl, qty=qty, value=val)
    return out


def _parse_summary_bar(rows: list[list[str]], today: date) -> tuple[Optional[Bar], bool]:
    """2 баганатай (нэр | утга) хураангуй хүснэгтээс сүүлийн арилжааны өдрийн мөрийг задлана.

    Буцаах утга: `(Bar, has_explicit_date)` — хуудсанд огноо байхгүй үед `has_explicit_date=False` байна."""
    info: dict[str, float] = {}
    day: Optional[date] = None
    for cells in rows:
        if len(cells) < 2:
            continue
        k = cells[0].strip().lower()
        v = _num(cells[1])
        if v is not None:
            info[k] = v
        elif day is None and "огноо" in k:
            day = _parse_date(cells[1], today)

    cl = _find(info, "хаалтын ханш")
    if not cl or cl <= 0:
        return None, False
    op = _find(info, "нээлтийн ханш") or cl
    hi = _find(info, "дээд ханш", "өдрийн дээд") or max(op, cl)
    lo = _find(info, "доод ханш", "өдрийн доод") or min(op, cl)
    # "хэлцлийн тоо" нь хувьцааны тоо ширхэг биш тул qty баганад оруулахгүй
    qty = _find(info, "тоо ширхэг", "арилжаалагдсан", "ширхэг", "тоо хэмжээ", skip=("өмнөх", "хэлцл")) or 0.0
    val = _find(info, "үнийн дүн", "арилжааны дүн") or 0.0
    return Bar(day=day or today, open=op, high=max(hi, op, cl), low=min(lo, op, cl), close=cl, qty=qty, value=val), (day is not None)


def parse_history(html: str, today: date) -> list[Bar]:
    """'Арилжааны мэдээлэл' хуудаснаас олон өдрийн түүх болон сүүлийн арилжааны өдрийн ханшийг задлана.

    Олон өдрийн хүснэгт олдвол түүний бодит огноотой бүх өдрийг (хуучнаас шинэ рүү) буцаана — огноогүй
    хураангуй хүснэгтээс амралтын/одоогийн өдрийн (`today`) хиймэл мөр үүсгэхгүй."""
    p = _Rows()
    p.feed(html)

    by_day = _parse_table_rows(p.rows, today)
    summary, has_date = _parse_summary_bar(p.rows, today)
    if summary is not None and (has_date or not by_day):
        old = by_day.get(summary.day)
        if old is None:
            by_day[summary.day] = summary
        elif not old.qty and summary.qty:
            by_day[summary.day] = summary
    return [by_day[d] for d in sorted(by_day)]


#: Сүүлийн `fetch` дуудлагад хуудасны огноо нь `today`-ээс өөр байсан тикерүүд
STALE: list[str] = []
#: Сүүлийн `fetch` дуудлагад сүлжээ/HTTP алдаа гарсан тикерүүд
ERRORS: list[str] = []
#: Сүүлийн `fetch` дуудлагын өнөөдрийн огноо
_LAST_TODAY: Optional[date] = None


def _days_needed(inputs: Optional[Path], ticker: str, today: date, default_days: int) -> int:
    """`inputs/prices/<T>.csv`-ийн сүүлийн өдрөөс `today` хүртэлх дутуу хоногийн тоог тооцно."""
    if not inputs:
        return default_days
    pp = inputs / "prices" / f"{ticker}.csv"
    if not pp.exists():
        return default_days
    try:
        existing = read_csv(pp)
    except Exception:
        return default_days
    if not existing:
        return default_days
    gap = (today - existing[-1].day).days
    return min(max(default_days, gap + 7), 365)


def fetch(
    raw_dir: Optional[Path],
    today: date,
    client: Optional[Client] = None,
    *,
    only_today: bool = False,
    days: int = 60,
    inputs: Optional[Path] = None,
) -> dict[str, list[Bar]]:
    """8 тикерийн хуудсыг татаж задлана. Тикер -> [Bar] (хуучнаас шинэ рүү).

    `only_today=False` (анхдагч): амралтын болон баярын өдөр, эсвэл гараар ажиллуулахад хамгийн сүүлийн
    арилжааны өдрийн хаалтын ханш болон хуудсанд буй бүх дутуу өдрийн мөрийг авна.
    `only_today=True`: зөвхөн яг `today` огноотой мөрийг авч, өөр өдөр байвал `STALE`-д тэмдэглэнэ."""
    global _LAST_TODAY
    _LAST_TODAY = today
    client = client or Client(base_url=BASE, timeout=40)
    out: dict[str, list[Bar]] = {}
    STALE.clear()
    ERRORS.clear()
    for t in TICKERS:
        if t not in SECURITY_IDS:
            continue
        span = _days_needed(inputs, t, today, days)
        try:
            html = client.text(url_for(t, today, days=span))
        except Exception as e:
            log.warning("%s: татаж чадсангүй: %s", t, e)
            ERRORS.append(f"{t}: {type(e).__name__}: {e}")
            continue
        if raw_dir:
            raw_dir.mkdir(parents=True, exist_ok=True)
            (raw_dir / f"{t}.html").write_text(html, "utf-8")

        bars = parse_history(html, today)
        if not bars:
            log.info("%s: хаалтын ханш олдсонгүй", t)
        elif only_today and bars[-1].day != today:
            log.info("%s: %s өдөр арилжаа болоогүй (хуудас %s-ийн ханш) — алгасав", t, today, bars[-1].day)
            STALE.append(t)
            bars = []
        else:
            if bars[-1].day != today:
                STALE.append(t)
            log.info("%s: сүүлийн хаалт %s (%s), татсан %d өдөр", t, f"{bars[-1].close:g}", bars[-1].day, len(bars))
        if bars:
            out[t] = bars
        client.sleep()
    return out


# ------------------------------------------------------------------ inputs/-д бичих
def apply(history: dict[str, list[Bar]], inputs: Path) -> list[str]:
    """`prices/<T>.csv`-д бүх шинэ/дутуу өдрүүдийг нэгтгэж, `market.csv` дахь ханш/огноог сүүлийн хаалтаар шинэчилнэ."""
    path = inputs / "market.csv"
    with open(path, newline="", encoding="utf-8") as fh:
        rd = csv.DictReader(fh)
        fields = rd.fieldnames or []
        rows = list(rd)
    done = []
    for r in rows:
        t = r["ticker"].strip().upper()
        new = history.get(t)
        if not new:
            continue
        pp = inputs / "prices" / f"{t}.csv"
        bars = {b.day: b for b in (read_csv(pp) if pp.exists() else [])}
        # Олон өдрийн албан ёсны түүх татагдсан бол түүний сүүлийн бодит огнооноос хойших хиймэл огноог (жнь: амралтын өдөр) цэвэрлэнэ
        if len(new) >= 2 and _LAST_TODAY is not None:
            last_real = new[-1].day
            for bogus in [d for d in bars if last_real < d <= _LAST_TODAY]:
                del bars[bogus]
        added = sum(1 for b in new if b.day not in bars)
        for b in new:                                    # өдөр аль хэдийн байвал ширхэг, дүнг 0-ээр дарахгүй
            old = bars.get(b.day)
            if old and not b.qty and old.qty:
                b = Bar(b.day, b.open, max(b.high, old.high), min(b.low, old.low), b.close, old.qty, b.value or old.value)
            elif old and not b.value and old.value:
                b = Bar(b.day, b.open, max(b.high, old.high), min(b.low, old.low), b.close, b.qty, old.value)
            bars[b.day] = b
        merged = [bars[d] for d in sorted(bars)]
        write_csv(pp, merged)
        last = merged[-1]
        r["price"] = f"{last.close:g}"
        r["price_date"] = last.day.isoformat()
        done.append(f"{t} {last.close:g} ({last.day}), +{added} шинэ өдөр")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    return done
