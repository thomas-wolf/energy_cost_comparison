"""Export der Stromkosten eines Abrechnungsmonats nach Actual Budget.

Die Stromrechnung steht in Actual als eine Buchung. Diese Buchung wird zu einem Split mit den Kategorien
Auto laden, Warmwasser, Heizen und Haus (Namen in der Konfiguration). Die Anteile stammen aus der Solarumlage
(Netzkosten je Verbraucher nach Autarkiegrad), werden auf den tatsächlichen Rechnungsbetrag skaliert, weil der Zähler im
Wechselrichter nicht exakt dem Stromzähler entspricht. Rundungsreste gehen ins Haus. Es wird nichts gelöscht.

Zugriff über die Python-Bibliothek actualpy (nur bei Bedarf importiert).
"""
import datetime
import decimal
import threading

from . import compare

KEYS = ("ev", "dhw", "heat", "rest")
LABELS = {"ev": "Auto", "dhw": "Warmwasser", "heat": "Heizung", "rest": "Haus"}
_lock = threading.Lock()


class ExportError(Exception):
    """Fehler mit lesbarer Meldung für das Dashboard."""


def enabled(cfg):
    a = cfg.get("actual") or {}
    return bool(a.get("url") and a.get("budget") and a.get("password"))


def allocate(cats, recon, bill_eur):
    """Verteilt den Rechnungsbetrag in Cent auf Auto, Warmwasser, Heizung, Haus.

    Gewicht: Netzkosten je Verbraucher (Octopus). Das Haus trägt zusätzlich Grundgebühr abzüglich Einspeisevergütung.
    """
    raw = {k: 0.0 for k in KEYS}
    for c in cats:
        if c["id"] in raw:
            raw[c["id"]] = max(c["cost_octopus_eur"], 0.0)
    raw["rest"] = max(raw["rest"] + recon["fee_octopus_eur"] - recon["credit_octopus_eur"], 0.0)
    total = sum(raw.values())
    bill_cents = int(round(bill_eur * 100))
    if total <= 0 or bill_cents <= 0:
        raise ExportError("Für den Zeitraum liegen keine Kosten oder kein Rechnungsbetrag vor.")
    scale = bill_cents / (total * 100)
    cents = {k: int(round(raw[k] * 100 * scale)) for k in KEYS}
    cents["rest"] = bill_cents - sum(v for k, v in cents.items() if k != "rest")
    if cents["rest"] < 0:
        raise ExportError("Die Aufteilung ergibt einen negativen Haus-Anteil. Prüfe den Rechnungsbetrag und den Zeitraum.")
    return cents, bill_cents / 100.0 / (total if total else 1)


def plan(cfg, db, tariffs, d_from, d_to, bill_eur):
    if not d_from or not d_to:
        raise ExportError("Bitte Zeitraum (von/bis) wählen, am besten über „Letzter Abrechnungsmonat“.")
    res = compare.compute(cfg, db, tariffs, d_from, d_to)
    sol = res.get("solar")
    if not sol:
        raise ExportError("Keine Solar-/Verbrauchsdaten für den Zeitraum.")
    tot = sol["total"]
    computed = tot["recon"]["total_octopus_eur"]
    if bill_eur is None or bill_eur <= 0:
        bill_eur = round(computed, 2)
    cents, factor = allocate(tot["cats"], tot["recon"], bill_eur)
    names = cfg["actual"]["categories"]
    parts = [{"id": k, "label": LABELS[k], "category": names[k], "cents": cents[k], "eur": cents[k] / 100.0} for k in KEYS if cents[k]]
    return {"from": d_from.isoformat(), "to": d_to.isoformat(), "bill_eur": bill_cents_eur(cents), "computed_eur": computed,
            "factor": factor, "parts": parts, "days": tot["days"]}


def bill_cents_eur(cents):
    return sum(cents.values()) / 100.0


def label_for(d_from, d_to):
    return f"{d_from:%d.%m.%Y}–{d_to:%d.%m.%Y}"


def find_bill(s, acfg, d_from, d_to, bill_cents):
    """Sucht die noch ungesplittete Ausgabe mit genau diesem Betrag kurz nach dem Abrechnungsmonat."""
    from actual import queries

    end = d_to + datetime.timedelta(days=int(acfg.get("search_days_after", 40)) + 1)  # Ende ist exklusiv
    kw = {"account": acfg["account"]} if acfg.get("account") else {}
    found = queries.get_transactions(s, start_date=d_from, end_date=end, amount=decimal.Decimal(-bill_cents) / 100, **kw)
    return [t for t in found if not t.is_child and not t.is_parent]


def split_transaction(s, t, parts, label, categories):
    """Macht aus der Buchung t einen Split: t wird Eltern-Buchung, die Anteile werden Kinder (gleiches Datum, Konto, Payee)."""
    from actual import queries

    for p in parts:
        cat = queries.get_category(s, p["category"])
        if cat is None:
            raise ExportError(f"Kategorie „{p['category']}“ gibt es in Actual nicht. Bitte anlegen oder in der Konfiguration anpassen.")
        categories[p["id"]] = cat
    for p in parts:
        child = queries.create_transaction_from_ids(
            s, t.get_date(), t.acct, t.payee_id, f"Strom {label}: {p['label']}", categories[p["id"]].id,
            decimal.Decimal(-p["cents"]) / 100, cleared=bool(t.cleared), process_payee=False)
        child.is_child, child.is_parent, child.parent_id = 1, 0, t.id
    t.is_parent, t.category_id = 1, None
    return t


def _open(acfg):
    try:
        from actual import Actual
    except ImportError as e:  # pragma: no cover
        raise ExportError("Die Bibliothek actualpy fehlt im Container (requirements.txt, neu bauen).") from e
    return Actual(base_url=acfg["url"], password=acfg["password"], file=acfg["budget"],
                  encryption_password=acfg.get("encryption_password") or None)


def run(cfg, db, tariffs, d_from, d_to, bill_eur, confirm=False):
    """Vorschau (confirm=False) oder tatsächliche Buchung (confirm=True). Gibt Plan und gefundene Buchung zurück."""
    if not enabled(cfg):
        raise ExportError("Actual ist nicht konfiguriert (actual.url, actual.budget und ACTUAL_PASSWORD).")
    acfg = cfg["actual"]
    pl = plan(cfg, db, tariffs, d_from, d_to, bill_eur)
    with _lock, _open(acfg) as actual:
        s = actual.session
        cands = find_bill(s, acfg, d_from, d_to, int(round(pl["bill_eur"] * 100)))
        if not cands:
            raise ExportError(f"In Actual gibt es keine ungesplittete Ausgabe über {pl['bill_eur']:.2f} € zwischen "
                              f"{d_from:%d.%m.%Y} und {acfg.get('search_days_after', 40)} Tagen nach {d_to:%d.%m.%Y}. "
                              "Betrag oder Konto prüfen; bereits gesplittete Buchungen werden übergangen.")
        if len(cands) > 1:
            raise ExportError(f"{len(cands)} Buchungen über {pl['bill_eur']:.2f} € passen. Bitte in der Konfiguration das Konto "
                              "(actual.account) eingrenzen.")
        t = cands[0]
        pl["transaction"] = {"date": t.get_date().isoformat(), "account": t.account.name if t.account else None,
                             "payee": t.payee.name if t.payee else None, "notes": t.notes, "eur": float(t.get_amount())}
        pl["done"] = False
        if confirm:
            split_transaction(s, t, pl["parts"], label_for(d_from, d_to), {})
            actual.commit()
            pl["done"] = True
    return pl
