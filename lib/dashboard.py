"""API de solo lectura y recursos locales del dashboard, independiente del prefijo del proxy."""
import contextlib
import hmac
import ipaddress
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit

import analytics

SLOTS = threading.BoundedSemaphore(2)
ADMIN_SLOT = threading.BoundedSemaphore(1)
GEOIP_COUNTRY_DB = "/etc/nginx/geo/GeoLite2-Country.mmdb"
OPERATIONS = {
    "block-user": "Bloquear cuenta", "unblock": "Desbloquear cuenta", "ack": "Cerrar alerta",
    "release-held": "Liberar retenidos", "resolve-user": "Resolver como falso positivo",
    "delete-held": "Eliminar retenidos", "purge-user-queue": "Purgar salida externa",
}
ASSETS = {"": ("index.html", "text/html"), "assets/app.js": ("app.js", "application/javascript"),
          "assets/style.css": ("style.css", "text/css")}


class Filters:
    def __init__(self, query):
        now = time.time()
        self.end = float(query.get("to", [int(now // 60 + 1) * 60])[0])
        self.start = float(query.get("from", [int((now - 86400) // 60) * 60])[0])
        import math
        if not all(math.isfinite(v) for v in (self.start, self.end)) or not (
                now - analytics.RETENTION - 60 <= self.start < self.end <= now + 120):
            raise ValueError("Periodo inválido: seleccione un intervalo dentro de los últimos 60 días")
        # Los agregados son por minuto; mostrar explícitamente el intervalo efectivo.
        self.start = int(self.start // 60) * 60
        self.end = int((self.end + 59) // 60) * 60
        bucket = query.get("bucket", ["auto"])[0]
        duration = self.end - self.start
        if bucket == "auto":
            bucket = "minute" if duration <= 6 * 3600 else "hour" if duration <= 14 * 86400 else "day"
        if bucket not in ("minute", "hour", "day"):
            raise ValueError("Agrupación no válida")
        self.step = {"minute": 60, "hour": 3600, "day": 86400}[bucket]
        if duration / self.step > 1500:
            raise ValueError("Demasiados puntos: agrupe por horas o días")
        self.bucket = bucket
        self.accounts = list(dict.fromkeys(query.get("user", [])))
        if len(self.accounts) > 200 or any(len(a) > 320 for a in self.accounts):
            raise ValueError("Seleccione como máximo 200 usuarios por consulta")
        self.ignored = query.get("ignored", ["all"])[0]
        self.origin = query.get("origin", ["all"])[0]
        self.destination = query.get("destination", ["all"])[0]
        if self.ignored not in ("all", "exclude", "only") or self.origin not in ("all", "smtp", "local") or self.destination not in ("all", "local", "remote", "unknown"):
            raise ValueError("Filtro no válido")
        self.offset = int(query.get("offset", [0])[0])
        if not 0 <= self.offset <= 1000000:
            raise ValueError("Paginación no válida")

    def users(self):
        clauses, args = ["1=1"], []
        if self.accounts:
            clauses.append("u.account IN (%s)" % ",".join("?" for _ in self.accounts))
            args.extend(self.accounts)
        if self.ignored != "all":
            clauses.append("u.ignored=?")
            args.append(int(self.ignored == "only"))
        if self.origin != "all":
            clauses.append("u.origin=?")
            args.append(self.origin)
        return " AND ".join(clauses), args

    def where(self, alias="b", time_column="minute", destination=True):
        sql, args = self.users()
        sql += " AND %s.%s>=? AND %s.%s<?" % (alias, time_column, alias, time_column)
        args += [self.start, self.end]
        if destination and self.destination != "all":
            sql += " AND %s.destination=?" % alias
            args.append(self.destination)
        return sql, args


def overview(db, filters):
    f = filters
    where, args = f.where()
    graph = [dict(r) for r in db.execute(
        "SELECT CAST(b.minute/? AS INTEGER)*? AS at,b.destination,SUM(b.messages) messages,SUM(b.recipients) recipients "
        "FROM buckets b JOIN users u ON u.account=b.account WHERE " + where + " GROUP BY at,b.destination ORDER BY at",
        [f.step, f.step] + args)]
    totals = dict(db.execute("SELECT COALESCE(SUM(b.recipients),0) recipients,COALESCE(SUM(b.sent),0) sent,"
                             "COALESCE(SUM(b.deferred),0) deferred,COALESCE(SUM(b.bounced),0) bounced "
                             "FROM buckets b JOIN users u ON u.account=b.account WHERE " + where, args).fetchone())
    user_where, user_args = f.users()
    msg_sql = "SELECT COUNT(*) FROM messages m JOIN users u ON u.account=m.account WHERE " + user_where
    msg_sql += " AND m.accepted>=? AND m.accepted<? AND m.rejected=0"
    msg_args = user_args + [f.start, f.end]
    if f.destination != "all":
        msg_sql += " AND EXISTS(SELECT 1 FROM recipients r WHERE r.mid=m.id AND r.destination=?)"
        msg_args.append(f.destination)
    totals["messages"] = db.execute(msg_sql, msg_args).fetchone()[0]
    table = activity(db, f, where, args)
    event_where, event_args = f.where("e", "at")
    event_graph = [dict(r) for r in db.execute(
        "SELECT CAST(e.at/? AS INTEGER)*? at,e.kind,e.destination,COUNT(*) n FROM events e "
        "JOIN users u ON u.account=e.account WHERE " + event_where +
        " AND e.kind IN ('sent','rejected','held') GROUP BY 1,e.kind,e.destination ORDER BY 1", [f.step, f.step] + event_args)]
    # Bloqueos no tienen destinatario; se muestran también al seleccionar local/remoto.
    timeline_where, timeline_args = f.where("e", "at", destination=False)
    if f.destination != "all":
        timeline_where += " AND (e.kind IN ('blocked','unblocked') OR e.destination=?)"
        timeline_args.append(f.destination)
    has_clients = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='rejection_clients'").fetchone()
    clients_column, clients_join = (
        ("c.ip", " LEFT JOIN rejection_clients c ON c.event_id=e.id") if has_clients else ("NULL", ""))
    timeline = [dict(r) for r in db.execute(
        "SELECT e.at,e.account,u.label,e.kind,e.qid,e.detail,e.destination," + clients_column +
        " AS client_ip FROM events e JOIN users u ON u.account=e.account" + clients_join + " WHERE " +
        timeline_where + " AND e.kind!='sent' ORDER BY e.at DESC,e.rowid DESC LIMIT 100", timeline_args)]
    markers = [dict(r) for r in db.execute(
        "SELECT e.at,e.kind,u.label FROM events e JOIN users u ON u.account=e.account WHERE " +
        timeline_where + " AND e.kind IN ('blocked','unblocked') ORDER BY e.at", timeline_args)]
    totals["rejected"] = sum(r["n"] for r in event_graph if r["kind"] == "rejected")
    totals["held"] = sum(r["n"] for r in event_graph if r["kind"] == "held")
    active = [dict(r) for r in db.execute("SELECT a.kind,COUNT(*) n FROM active a JOIN users u ON u.account=a.account WHERE " +
                                         user_where + " GROUP BY a.kind", user_args)]
    # Mensajes cuyo sobre no está completo: no asignarlos arbitrariamente a local/remoto.
    incomplete = db.execute("SELECT COUNT(*) FROM messages m JOIN users u ON u.account=m.account WHERE " + user_where +
                            " AND m.accepted>=? AND m.accepted<? AND m.rejected=0 AND (m.expected IS NULL OR "
                            "m.expected>(SELECT COUNT(*) FROM recipients r WHERE r.mid=m.id))", user_args + [f.start, f.end]).fetchone()[0]
    return {"from": f.start, "to": f.end, "step": f.step, "bucket": f.bucket,
            "graph": graph, "event_graph": event_graph, "totals": totals, "active": active,
            "table": table[:100], "has_more": len(table) > 100, "offset": f.offset,
            "events": timeline, "markers": markers, "incomplete_messages": incomplete}


def activity(db, f, where, args):
    user_where, user_args = f.users()
    # Pivotar antes de paginar; incluir también cuentas con HOLD y sin aceptaciones en el intervalo.
    sql = """
        WITH destinations AS (
            SELECT b.account,b.destination,SUM(b.messages) messages,SUM(b.recipients) recipients,
                   SUM(b.sent) sent,SUM(b.deferred) deferred,SUM(b.bounced) bounced
            FROM buckets b JOIN users u ON u.account=b.account WHERE """ + where + """
            GROUP BY b.account,b.destination HAVING SUM(b.messages)>0
        ), holds AS (
            SELECT a.account,COUNT(*) n FROM active a JOIN users u ON u.account=a.account
            WHERE a.kind='held' AND """ + user_where + """ AND ? IN ('all','remote') GROUP BY a.account
        ), page AS (
            SELECT account,SUM(recipients) recipients FROM (
                SELECT account,recipients FROM destinations UNION ALL SELECT account,0 FROM holds
            ) GROUP BY account ORDER BY recipients DESC,account LIMIT 101 OFFSET ?
        )
        SELECT u.account,u.label,u.origin,u.ignored,d.destination,d.messages,d.recipients,d.sent,d.deferred,d.bounced,
               COALESCE(h.n,0) held,EXISTS(SELECT 1 FROM active a WHERE a.kind='blocked' AND a.identity=u.account) blocked
        FROM page p JOIN users u ON u.account=p.account LEFT JOIN destinations d ON d.account=p.account
        LEFT JOIN holds h ON h.account=p.account ORDER BY p.recipients DESC,p.account,d.destination
    """
    grouped = {}
    for row in db.execute(sql, args + user_args + [f.destination, f.offset]):
        entry = grouped.setdefault(row["account"], {k: row[k] for k in (
            "account", "label", "origin", "ignored", "held", "blocked")})
        if row["destination"]:
            entry.setdefault("destinations", {})[row["destination"]] = {
                k: row[k] for k in ("messages", "recipients", "sent", "deferred", "bounced")}
    return list(grouped.values())


@contextlib.contextmanager
def operational_db(directory):
    with contextlib.closing(analytics.connect(Path(directory) / "state.sqlite3", readonly=True)) as db:
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        db.execute("BEGIN")
        yield db


def rejection_details(events):
    for event in events:
        client_ip = event.pop("client_ip")
        if event["kind"] != "rejected":
            continue
        detail = event["detail"]
        prefix = re.match(r"(?:milter-)?(?:reject|discard): .*?: (?=\d{3}\b|\d\.\d)", detail)
        reason = detail[prefix.end():].split("; from=", 1)[0] if prefix else detail.split("; from=", 1)[0]
        reason = "SPAM REJECTED" if "spam message rejected" in reason.casefold() else reason
        envelope = {key: re.search(r"(?:^|[; ])" + key + r"=<([^>]*)>", detail) for key in ("from", "to")}
        event["rejection"] = {"reason": reason, "sender": envelope["from"][1] if envelope["from"] else None,
                              "recipient": envelope["to"][1] if envelope["to"] else None, "subject": None,
                              "ip": client_ip or analytics.rejection_ip(detail), "country": None}


def queued_rejection_details(events, db):
    for event in events:
        rejection = event.get("rejection")
        if rejection is None or not event["qid"] or event["qid"] == "NOQUEUE":
            continue
        # Exigir también el rechazo operativo exacto: el ID de Postfix puede reutilizarse.
        detail = event["detail"]
        match = db.execute(
            "SELECT m.id,m.created,m.account,m.subject,m.ip FROM messages m WHERE m.qid=? AND m.created<=? "
            "AND EXISTS(SELECT 1 FROM rejections r WHERE r.qid=m.qid AND r.account=? AND r.at=? "
            "AND substr(rtrim(r.log_line,char(13,10)),-length(?))=?) ORDER BY m.created DESC,m.id DESC LIMIT 1",
            (event["qid"], event["at"], event["account"], event["at"], detail, detail)).fetchone()
        if match and match["account"] == event["account"]:
            rejection["subject"] = match["subject"]
            if not rejection["ip"]:
                # Sin mayor precisión temporal, una cola reutilizada en ese mismo segundo es ambigua.
                ambiguous = match["created"] == event["at"] and db.execute(
                    "SELECT 1 FROM messages WHERE qid=? AND id<? LIMIT 1", (event["qid"], match["id"])).fetchone()
                if not ambiguous:
                    rejection["ip"] = analytics.normalized_ip(match["ip"])


def rejection_countries(events):
    by_ip = {}
    for event in events:
        rejection = event.get("rejection")
        if rejection and rejection["ip"]:
            address = ipaddress.ip_address(rejection["ip"])
            address = getattr(address, "ipv4_mapped", None) or address
            if address.is_global and not address.is_multicast:
                by_ip.setdefault(str(address), []).append(rejection)
    if not by_ip:
        return
    try:
        import maxminddb
    except (ImportError, OSError):
        return
    try:
        # Leer una copia para no mapear un fichero que el actualizador podría estar reemplazando.
        with maxminddb.open_database(GEOIP_COUNTRY_DB, mode=maxminddb.MODE_MEMORY) as reader:
            for ip, rejections in by_ip.items():
                record = reader.get(ip) or {}
                names = record.get("country", {}).get("names", {})
                country = names.get("es") or names.get("en")
                if isinstance(country, str) and country:
                    for rejection in rejections:
                        rejection["country"] = country
    except Exception:
        # La base y su lector son opcionales: la IP ya está en la respuesta.
        pass


def account_states(db, account=None):
    args = () if account is None else (account,)
    condition = "" if account is None else " WHERE account=?"
    accounts = {}
    for table, field, columns in (
        ("incidents", "incident", "id,opened,reason,peak,maximum,period,base_maximum"),
        ("blocks", "block", "incident"),
        ("held", "held", "qid,held_at,fingerprint"),
    ):
        where = condition
        if table == "incidents":
            where += (" AND " if where else " WHERE ") + "acked IS NULL"
        for row in db.execute("SELECT account," + columns + " FROM " + table + where + " ORDER BY account,2", args):
            entry = accounts.setdefault(row["account"], {"incident": None, "block": None, "held": []})
            state = {key: row[key] for key in columns.split(",")}
            if field == "held":
                entry[field].append(state)
            else:
                entry[field] = state
    guards = {key: analytics.value(db, key, False) for key in ("guard_installed", "local_guard_installed")}
    paused = bool(analytics.value(db, "recovery_pause"))
    for identity, entry in accounts.items():
        guard = guards["local_guard_installed" if identity.startswith("local:") else "guard_installed"]
        entry["revision"] = analytics.digest(entry, guard, paused)
        allowed = ["purge-user-queue"]
        if entry["incident"]:
            allowed.append("ack")
        if entry["held"]:
            allowed.extend(("release-held", "delete-held"))
        if not paused:
            allowed.append("resolve-user")
            if entry["block"]:
                allowed.append("unblock")
            elif guard:
                allowed.append("block-user")
        entry["actions"] = allowed
    return accounts


def held_messages(db, account, held):
    messages = []
    for item in held:
        mail = db.execute(
            "SELECT id,account,sender,subject FROM messages WHERE qid=? AND created<=? "
            "ORDER BY created DESC,id DESC LIMIT 1", (item["qid"], item["held_at"])).fetchone()
        if mail and mail["account"] != account:
            mail = None
        recipients = [r[0] for r in db.execute(
            "SELECT address FROM recipients WHERE mid=? ORDER BY address", (mail["id"],))] if mail else []
        messages.append({"qid": item["qid"], "at": item["held_at"], "sender": mail["sender"] if mail else None,
                         "subject": mail["subject"] if mail else None, "recipients": recipients})
    return messages


def query(directory, endpoint, params, operator=False):
    if endpoint == "held":
        account = params.get("account", [""])[0]
        if not account or len(account) > 320:
            raise ValueError("Cuenta no válida")
        with operational_db(directory) as source:
            state = account_states(source, account).get(account)
            return {"held": held_messages(source, account, state["held"]) if state else []}
    path = Path(directory) / "analytics.sqlite3"
    with contextlib.closing(analytics.connect(path, readonly=True)) as db:
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        db.execute("BEGIN")
        if endpoint == "users":
            search = params.get("search", [""])[0][:200]
            offset = int(params.get("offset", [0])[0])
            if not 0 <= offset <= 1000000:
                raise ValueError("Paginación no válida")
            rows = [dict(r) for r in db.execute(
                "SELECT account,label,origin,ignored,domains,last_seen FROM users WHERE "
                "instr(lower(account||' '||label||' '||domains),lower(?))>0 ORDER BY label,account LIMIT 101 OFFSET ?", (search, offset))]
            result = {"users": rows[:100], "has_more": len(rows) > 100, "offset": offset}
        elif endpoint == "overview":
            result = overview(db, Filters(params))
            rejection_details(result["events"])
            result["problems"] = None
            try:
                with operational_db(directory) as source:
                    accounts = account_states(source)
                    for row in result["table"]:
                        state = accounts.get(row["account"])
                        row["alert"] = bool(state and state["incident"])
                        row["blocked"] = bool(state and state["block"])
                        row["held"] = len(state["held"]) if state else 0
                    result["problems"] = [
                        {"account": account, "label": label[0] if label else account,
                         "origin": "local" if account.startswith("local:") else "smtp",
                         "incident": state["incident"], "blocked": bool(state["block"]), "held": len(state["held"]),
                         "revision": state["revision"] if operator else None, "actions": state["actions"] if operator else []}
                        for account, state in accounts.items()
                        for label in [db.execute("SELECT label FROM users WHERE account=?", (account,)).fetchone()]]
                    queued_rejection_details(result["events"], source)
            except (OSError, sqlite3.Error, ValueError):
                pass  # El histórico sigue disponible si el estado operativo está temporalmente inaccesible.
        else:
            raise LookupError("Ruta no encontrada")
        result["history"] = {k: analytics.value(db, k) for k in (
            "updated_at", "analysed_until", "started_at", "coverage", "dropped", "loss_detected_at", "checked_at", "backup_at", "restored_at")}
        try:
            result["worker"] = json.loads((Path(directory) / "analytics-status.json").read_text())
        except (OSError, ValueError):
            result["worker"] = {"ok": False, "error": "Trabajador aún no disponible"}
    if endpoint == "overview":
        rejection_countries(result["events"])
    return result


def operator_name(handler, directory):
    if handler.client_address[0] != "127.0.0.1":
        return None
    tokens = handler.headers.get_all("X-Outbound-Spam-Admin", [])
    actors = handler.headers.get_all("X-Outbound-Spam-Operator", [])
    if len(tokens) != 1 or len(actors) != 1:
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", tokens[0]) or not re.fullmatch(r"[\w.@+-]{1,128}", actors[0], re.ASCII):
        return None
    path = Path(directory) / "dashboard-admin.token"
    try:
        analytics.private(path)
        with path.open(encoding="ascii") as stream:
            secret = stream.read(66).strip()
    except (OSError, ValueError):
        return None
    return actors[0] if hmac.compare_digest(tokens[0], secret) else None


def perform(handler, operator, command):
    from runtime import audit
    if not operator or not command:
        return 403, {"error": "Administración web no autorizada"}
    if (handler.headers.get_all("X-Outbound-Spam-Confirm") != ["yes"]
            or handler.headers.get_all("Content-Type") != ["application/json"]
            or handler.headers.get_all("Transfer-Encoding")):
        raise ValueError("Confirmación no válida")
    lengths = handler.headers.get_all("Content-Length", [])
    if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 4:
        raise ValueError("Solicitud no válida")
    length = int(lengths[0])
    if not 0 < length <= 2048:
        raise ValueError("Solicitud no válida")
    payload = json.loads(handler.rfile.read(length))
    if not isinstance(payload, dict):
        raise ValueError("Solicitud no válida")
    account, action, revision = (payload.get(key) for key in ("account", "action", "revision"))
    if (not all(isinstance(value, str) for value in (account, action, revision))
            or not 0 < len(account) <= 320 or any(c.isspace() or ord(c) < 32 for c in account)
            or action not in OPERATIONS or not re.fullmatch(r"[a-f0-9]{64}", revision)):
        raise ValueError("Acción o cuenta no válida")
    if not ADMIN_SLOT.acquire(blocking=False):
        return 409, {"error": "Hay otra acción en curso. Actualiza la tabla antes de reintentar."}
    fields = {"operador": operator, "accion": action, "cuenta": account}
    try:
        audit("accion_web_solicitada", **fields)
        result = subprocess.run(command + ["--" + action + "=" + account, "--dashboard-state=" + revision],
                                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace")
        audit("accion_web_finalizada", codigo=result.returncode, **fields)
        if result.returncode:
            return 409, {"error": (result.stderr.strip() or result.stdout.strip() or "No se completó la acción")[-2000:]}
        return 200, {"message": result.stdout.strip()[-2000:]}
    except OSError:
        audit("accion_web_finalizada", codigo=1, **fields)
        raise
    finally:
        ADMIN_SLOT.release()


def serve(handler, directory, command=None):
    """Devuelve False cuando la ruta no pertenece al dashboard."""
    parsed = urlsplit(handler.path)
    if parsed.path == "/dashboard" and handler.command == "GET":
        handler.send_response(308)
        handler.send_header("Location", "dashboard/")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if not parsed.path.startswith("/dashboard/"):
        return False
    relative = parsed.path[len("/dashboard/"):]
    status, kind = 200, "application/json"
    try:
        if handler.command == "POST":
            if relative != "api/action" or parsed.query:
                raise LookupError("Ruta no encontrada")
            status, result = perform(handler, operator_name(handler, directory), command)
            body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        elif relative in ASSETS:
            filename, kind = ASSETS[relative]
            from runtime import dashboard_asset
            body = dashboard_asset(filename)
        elif relative.startswith("api/"):
            if len(parsed.query) > 16384:
                raise ValueError("Consulta demasiado larga")
            if not SLOTS.acquire(blocking=False):
                raise sqlite3.OperationalError("Dashboard ocupado; reintente en unos segundos")
            try:
                operator = bool(command and relative == "api/overview" and operator_name(handler, directory))
                body = json.dumps(query(directory, relative[4:], parse_qs(parsed.query, max_num_fields=220), operator),
                                  ensure_ascii=False, allow_nan=False).encode("utf-8")
            finally:
                SLOTS.release()
        else:
            raise LookupError("Ruta no encontrada")
    except LookupError as exc:
        status, body = 404, json.dumps({"error": str(exc)}).encode()
    except (ValueError, OverflowError) as exc:
        status, body = 400, json.dumps({"error": str(exc)}).encode()
    except (sqlite3.Error, OSError) as exc:
        status, body = 503, json.dumps({"error": "Histórico no disponible: " + str(exc)}).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", kind + "; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store" if kind == "application/json" else "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
    handler.end_headers()
    handler.wfile.write(body)
    return True
