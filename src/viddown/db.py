"""SQLite: fronta, historie a drobný klíč-hodnota sklad.

Fronta = úlohy se stavem new/probing/confirm/queued/running.
Historie = koncové stavy done/failed/cancelled/skipped.
Pořadí určuje sloupec pos (reálné číslo), takže jde vkládat i mezi existující úlohy.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
create table if not exists jobs (
    id integer primary key autoincrement,
    url text not null,
    title text,
    status text not null default 'new',
    kind text not null default 'video',     -- video | playlist | channel
    method text,
    parent_id integer,
    pos real not null,
    paused integer not null default 0,
    source text not null default 'gui',     -- gui | cli | telegram
    tg_chat text,
    tg_msg text,
    auto_confirm integer not null default 0,
    subdir text,
    info text,                              -- JSON z kontroly URL
    thumb_url text,
    channel text,
    duration real,
    height integer,
    size_est integer,
    approx integer not null default 0,
    progress real,
    downloaded integer,
    total integer,
    speed real,
    eta integer,
    filepath text,
    filesize integer,
    error text,
    error_kind text,
    attempts integer not null default 0,
    not_before real,
    created_at real not null,
    updated_at real not null,
    started_at real,
    finished_at real
);
create index if not exists jobs_status on jobs(status);
create index if not exists jobs_parent on jobs(parent_id);
create index if not exists jobs_pos on jobs(pos);
create table if not exists kv (key text primary key, value text);
"""

ACTIVE = ("new", "probing", "confirm", "queued", "running")
FINAL = ("done", "failed", "cancelled", "skipped")

# Migrace schématu. Verze se ukládá do `pragma user_version`. Každá položka je (verze, SQL nebo funkce(conn)).
# NIKDY neupravujte hotovou migraci – změnu schématu přidejte jako novou položku na konec seznamu.
SUBSCRIPTIONS_V2 = """
create table subscriptions (
    id integer primary key autoincrement,
    url text not null,
    kind text not null default 'channel',      -- channel | playlist
    title text,
    thumb_url text,
    folder text not null,                       -- absolutní cesta, kam se ukládají videa odběru
    since text,                                 -- 'YYYY-MM-DD'; null = bez omezení (vše)
    tabs text,                                  -- JSON seznam záložek kanálu; null = globální nastavení
    enabled integer not null default 1,
    last_check real,
    last_error text,
    seen_old text,                              -- JSON seznam ID videí starších než 'since' (aby se nevyhodnocovala znovu)
    pending text,                               -- JSON: nalezená videa čekající na potvrzení (první kontrola nad prahem)
    created_at real not null,
    updated_at real not null
);
alter table jobs add column sub_id integer;      -- odběr, ze kterého úloha vznikla
alter table jobs add column target_dir text;     -- vlastní cílová složka úlohy (odběr), jinak download_dir
create index if not exists jobs_sub on jobs(sub_id);
"""

HISTORY_FLAGS_V3 = """
alter table jobs add column hide_sub integer not null default 0;      -- skryto v historii odběru
alter table jobs add column hide_global integer not null default 0;   -- skryto v celkové historii
"""

DOWNLOADS_V4 = """
create table downloads (
    id integer primary key autoincrement,
    job_id integer,
    ts real not null,              -- čas dokončení
    ok integer not null,           -- 1 = staženo, 0 = skončilo chybou
    bytes integer not null default 0,
    secs real,                     -- doba stahování
    channel text,
    site text,
    source text,
    method text,
    sub_id integer,
    error_kind text
);
create index downloads_ts on downloads(ts);
"""


def _site(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return urlparse(url or "").netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


def _downloads_v4(c) -> None:
    """Vytvoří statistickou tabulku a jednorázově ji naplní z dosavadních hotových a chybných úloh."""
    for stmt in _split_sql(DOWNLOADS_V4):
        c.execute(stmt)
    rows = c.execute("select id, url, status, filesize, started_at, finished_at, updated_at, channel, source, method, sub_id, error_kind "
                     "from jobs where kind='video' and status in ('done','failed')").fetchall()
    for r in rows:
        ts = r["finished_at"] or r["updated_at"]
        secs = max(0.0, r["finished_at"] - r["started_at"]) if r["finished_at"] and r["started_at"] else None
        c.execute("insert into downloads(job_id,ts,ok,bytes,secs,channel,site,source,method,sub_id,error_kind) values(?,?,?,?,?,?,?,?,?,?,?)",
                  (r["id"], ts, 1 if r["status"] == "done" else 0, r["filesize"] or 0 if r["status"] == "done" else 0, secs,
                   r["channel"], _site(r["url"]), r["source"], r["method"], r["sub_id"], r["error_kind"]))


PHASES_V5 = """
alter table jobs add column stage text;          -- aktuální fáze běžící úlohy: download | post | move
alter table downloads add column t_dl real;      -- doba stahování (s)
alter table downloads add column t_post real;    -- doba zpracování po stažení (ffmpeg: metadata, miniatura, titulky)
alter table downloads add column t_move real;    -- doba přesunu do cílové složky
"""

PAGE_SUBS_V6 = """
alter table subscriptions add column config text;    -- JSON nastavení odběru typu 'page' (vzor odkazů, stránkování)
"""

SUB_INTERVAL_V7 = """
alter table subscriptions add column check_hours real;   -- vlastní interval kontroly (h); null = globální nastavení
"""

CATALOG_V8 = """
create table catalog_sources (
    id integer primary key autoincrement,
    url text not null unique,
    kind text,                                  -- channel | playlist | video (po zjištění)
    title text,                                 -- název kanálu/playlistu (zobrazení, složka pro stahování)
    title_search text,                          -- normalizovaný název pro hledání
    thumb_url text,
    folder text,                                -- název složky pro stahování (jen kanál a playlist)
    status text not null default 'queued',      -- queued | scanning | done | error
    scan_mode text not null default 'new',      -- new = jen dosud nenabídnutá videa; all = nabídnout znovu i odmítnutá a stažená
    manual integer not null default 0,          -- 1 = zařazeno ručně (zjistí se hned i mimo časový rozvrh)
    error text,
    added_at real not null,
    last_scan real
);
create table catalog_items (
    id integer primary key autoincrement,
    source_id integer not null,
    key text not null,                          -- stabilní klíč videa ve zdroji ("extraktor id" jako v archivu yt-dlp, jinak adresa)
    url text not null,
    host text,                                  -- web videa (kvůli rozložení zátěže při zjišťování podrobností)
    title text,
    channel text,
    duration real,
    thumb_url text,
    thumb_alts text,                            -- JSON: záložní adresy miniatur od lepší k horší (největší varianty starším videím chybějí)
    thumb_file text,                            -- soubor miniatury ve složce katalogu; prázdný řetězec = stažení se nepodařilo
    height integer,                             -- nejvyšší dostupné rozlišení
    size integer,                               -- odhad velikosti v bajtech
    search text,                                -- normalizovaný název a kanál pro hledání
    pos integer not null default 0,             -- pořadí ve zdroji
    state text not null default 'new',          -- new | queued (viditelné), removed | done | gone (pamatované, skryté)
    downloaded_before integer not null default 0,
    rejected_before integer not null default 0,
    detail_state text not null default 'pending',   -- pending | fast_done | done | failed
    detail_error text,
    job_id integer,
    added_at real not null,
    updated_at real not null
);
create unique index catalog_items_key on catalog_items(source_id, key);
create index catalog_items_state on catalog_items(state, source_id, pos);
create index catalog_items_pending on catalog_items(source_id, pos) where detail_state='pending';
create index catalog_items_nothumb on catalog_items(source_id, pos) where thumb_file is null and thumb_url is not null;
create index catalog_items_height on catalog_items(height);
create index catalog_items_size on catalog_items(size);
alter table jobs add column catalog_item_id integer;   -- položka katalogu, ze které úloha vznikla
"""

CATALOG_ANIM_V9 = """
alter table catalog_items add column anim_url text;      -- adresa animovaného náhledu (gif, webp, mp4, webm), když ji web nabízí
alter table catalog_items add column anim_file text;     -- soubor v složce miniatur; null = čeká, '' = nepodařilo se
create index catalog_items_noanim on catalog_items(source_id, pos) where anim_file is null and anim_url is not null;
"""

CATALOG_DATE_V10 = """
alter table catalog_items add column published_at real;     -- datum zveřejnění videa (UTC, sekundy); null = nezjištěno, 0 = web ho nenabízí
alter table catalog_sources add column keep_total integer;  -- počet videí zdroje v době, kdy uživatel zvolil „Ponechat“ vyřízený zdroj
create index catalog_items_published on catalog_items(published_at);
"""

CATALOG_CHOOSE_V11 = """
alter table catalog_sources add column children text;       -- zdroj je seznam playlistů: JSON [{url, title, id}] k výběru (stav 'choose')
"""

CATALOG_OCR_V12 = """
alter table catalog_items add column ocr_text text;     -- text přečtený v miniatuře (OCR, experimentální); null = čeká, '' = žádný text nebo nepodařilo se
alter table catalog_items add column ocr_norm text;     -- týž text normalizovaný pro hledání (bez diakritiky, malá písmena)
"""

OCR_MENU_V13 = """
create table ocr_jobs (
    id integer primary key autoincrement,
    source_kind text not null,          -- catalog | queue | history | subs | file
    source_ref text not null,           -- id položky / úlohy / odběru:položky, u file cesta
    source_key text,                    -- zdroj pro učení variant: catalog:<source_id> | host webu | ''
    title text,
    picture text,                       -- soubor kopie obrázku v <data>/ocr/pictures (<id>.jpg)
    state text not null default 'queued',   -- queued | running | done | failed | cancelled
    raw_text text,                      -- text přímo z tesseractu (vybraná varianta)
    text text,                          -- text po použití aktivních pravidel (zobrazuje se)
    confidence real,                    -- jistota 0–100 (vážený průměr slov)
    dropped integer,                    -- počet vyřazených slov (pod prahem jistoty)
    variant text,                       -- vybraná varianta, např. r90+gray
    rules_applied text,                 -- JSON seznam id použitých pravidel
    corrected_text text,                -- ruční oprava (původní text se nemění)
    corrected_at real,
    error text,
    created_at real,
    started_at real,
    finished_at real
);
create index ocr_jobs_state on ocr_jobs(state, id);
create index ocr_jobs_finished on ocr_jobs(finished_at);
create table ocr_corrections (
    id integer primary key autoincrement,
    job_id integer not null,
    before text,
    after text,
    created_at real
);
create index ocr_corrections_job on ocr_corrections(job_id);
create table ocr_rules (
    id integer primary key autoincrement,
    src text not null,                  -- co OCR přečetlo
    dst text not null,                  -- čím to nahradit
    ctx text not null default 'any',    -- word | number | any
    hits integer not null default 0,    -- kolik oprav pravidlo potvrdilo (aktivní od ocr_rule_hits)
    applied integer not null default 0, -- kolikrát bylo použito při čtení
    enabled integer not null default 1,
    created_at real,
    updated_at real,
    unique(src, dst, ctx)
);
create table ocr_profiles (
    source_key text not null,
    variant text not null,
    tries integer not null default 0,
    wins integer not null default 0,
    conf_sum real not null default 0,
    primary key(source_key, variant)
);
"""

CAPTCHA_ARCHIVE_V14 = """
create table if not exists captcha_archive(
    id integer primary key autoincrement,
    job_id integer,                 -- číslo položky Keep2Share, pro kterou se captcha poslala
    created_at real not null,
    sent integer not null default 0,  -- 1 = Telegram ji přijal; 0 = uloženo, ale neodesláno
    path text not null,             -- celá cesta k souboru (jen obrázek, text odpovědi se neukládá)
    size integer not null default 0
);
create index if not exists captcha_archive_created on captcha_archive(created_at);
"""

# Migrace 12–15 (OCR a archiv captch) zůstaly kvůli číslování a existujícím databázím; funkce byly odstraněny a tabulky
# ocr_*, captcha_archive a sloupce catalog_items.ocr_* se už nepoužívají (nemažou se, ať se nemusí měnit číslování).
# Pozor: každá migrace zvedá user_version a starší VidDown novější schéma odmítne (SchemaTooNew). Návrat na verzi
# s nižším číslem poslední migrace (např. před migrací 16) proto jde jen s obnovou zálohy databáze pořízené před
# přepnutím (`rollback --restore-db`, ve zkušební době automaticky) – data vzniklá od přepnutí se ztratí.
MIGRATIONS: list[tuple[int, object]] = [
    (1, SCHEMA),   # základní schéma (VidDown 0.1.0)
    (2, SUBSCRIPTIONS_V2),   # odběry
    (3, HISTORY_FLAGS_V3),   # dvojí historie (celková + odběr)
    (4, _downloads_v4),      # statistiky stahování
    (5, PHASES_V5),          # fáze stahování
    (6, PAGE_SUBS_V6),       # odběr ze stránky s videi
    (7, SUB_INTERVAL_V7),    # vlastní interval kontroly odběru
    (8, CATALOG_V8),         # katalog: zdroje a videa k výběru
    (9, CATALOG_ANIM_V9),    # katalog: animované náhledy
    (10, CATALOG_DATE_V10),  # katalog: datum zveřejnění videí, volba u vyřízeného zdroje
    (11, CATALOG_CHOOSE_V11),  # katalog: zdroj se seznamem playlistů
    (12, CATALOG_OCR_V12),     # katalog: text v miniaturách (OCR)
    (13, OCR_MENU_V13),        # menu OCR: fronta, historie, opravy, pravidla, profily variant
    (14, CAPTCHA_ARCHIVE_V14),  # archiv captch Keep2Share (obrázky, bez textu odpovědi)
    (15, "alter table ocr_jobs add column moved_at real"),  # kdy skener přesunul obrázek do Processed_picture (měření délky čtení)
    (16, "alter table subscriptions add column by_playlist integer not null default 0"),   # odběr kanálu: videa do podsložek podle playlistů
]

# Indexy mimo verzované migrace: „if not exists“ při každém startu. Nezvedají user_version, takže samy o sobě návrat
# na starší VidDown neblokují (o nutnosti obnovy zálohy rozhoduje jen číslo schématu, viz MIGRATIONS výše).
INDEXES = [
    "create index if not exists jobs_finished on jobs(finished_at)",          # statistiky „dnes“ v proudu událostí
    # výběr úloh ke spuštění v runneru (stránkování podle pos jen přes čekající úlohy, bez dočasného B-stromu)
    "create index if not exists jobs_queued_pos on jobs(pos) where status='queued'",
    # souhrn katalogu (počty podle zdroje a stavu) čte jen tento index, bez přístupu k tabulce
    "create index if not exists catalog_items_summary on catalog_items(source_id, state, detail_state, downloaded_before, rejected_before)",
]


def _split_sql(script: str) -> list[str]:
    """Rozdělí skript na příkazy (kvůli transakci; executescript by ji předčasně potvrdil)."""
    out, buf = [], ""
    for line in script.splitlines():
        code = line.split("--", 1)[0]
        buf += code + "\n"
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


class SchemaTooNew(RuntimeError):
    """Databáze pochází z novější verze VidDown, než je tato."""


class DB:
    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()
        with self.conn() as c:
            c.execute("pragma journal_mode=wal")
        self.migrate()
        with self.conn() as c:
            for stmt in INDEXES:
                c.execute(stmt)
            c.execute("pragma optimize")            # na SQLite ≥ 3.46 aktualizuje statistiky plánovače; na starším je to bez účinku

    @property
    def schema_version(self) -> int:
        with self.conn() as c:
            return c.execute("pragma user_version").fetchone()[0]

    def migrate(self) -> list[int]:
        """Provede chybějící migrace. U existující databáze před tím uloží zálohu `<db>.v<stará verze>.bak`.
        Vrací seznam provedených verzí. Novější databázi než zná tento kód odmítne (ochrana před downgradem)."""
        latest = MIGRATIONS[-1][0]
        with self.conn() as c:
            cur = c.execute("pragma user_version").fetchone()[0]
            if cur > latest:
                raise SchemaTooNew(f"Databáze {self.path} má schéma verze {cur}, tato verze VidDown umí nejvýše {latest}. "
                                   "Spusťte novější VidDown, nebo obnovte zálohu databáze.")
            existing = c.execute("select 1 from sqlite_master where type='table' and name='jobs'").fetchone() is not None
            if cur == 0 and existing:
                cur = 1   # databáze z doby před migracemi = základní schéma
            pending = [m for m in MIGRATIONS if m[0] > cur]
            if not pending:
                if c.execute("pragma user_version").fetchone()[0] != latest:
                    c.execute(f"pragma user_version={latest}")
                return []
            if existing and cur >= 1:
                bak = self.path.with_name(f"{self.path.name}.v{cur}.bak")
                dst = sqlite3.connect(bak)
                try:
                    c.backup(dst)
                finally:
                    dst.close()
            done = []
            for ver, step in pending:
                try:
                    c.execute("begin immediate")
                    if c.execute("pragma user_version").fetchone()[0] >= ver:      # tutéž migraci mezitím provedl jiný proces (CLI a démon)
                        c.execute("rollback")
                        continue
                    if callable(step):
                        step(c)
                    else:
                        for stmt in _split_sql(str(step)):
                            c.execute(stmt)
                    c.execute(f"pragma user_version={int(ver)}")
                    c.execute("commit")
                except Exception:
                    if c.in_transaction:
                        c.execute("rollback")
                    raise
                done.append(ver)
            return done

    def _open(self, reader: bool = False) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("pragma synchronous=normal")      # WAL: při výpadku proudu jde nejvýš o poslední zápis, databáze se nepoškodí
        # čtecí spojení žijí trvale na každém vlákně poolu, proto malá cache (12 vláken × 2 MB); zápisová jsou krátká a mají větší
        c.execute("pragma cache_size=-2000" if reader else "pragma cache_size=-16000")
        if not reader:
            c.execute("pragma temp_store=memory")
        return c

    @contextmanager
    def conn(self):
        c = self._open()
        try:
            yield c
        finally:
            c.close()

    # ------------------------------------------------------------ úlohy
    def _next_pos(self, c) -> float:
        r = c.execute("select max(pos) from jobs").fetchone()[0]
        return (r or 0) + 1

    def add(self, url: str, source="gui", parent_id=None, pos=None, **fields) -> int:
        now = time.time()
        with self.conn() as c:
            c.execute("begin immediate")
            if pos is None:
                pos = self._next_pos(c)
            cols = {"url": url, "source": source, "parent_id": parent_id, "pos": pos,
                    "created_at": now, "updated_at": now, **fields}
            if "info" in cols and not isinstance(cols["info"], (str, type(None))):
                cols["info"] = json.dumps(cols["info"], ensure_ascii=False)
            q = f"insert into jobs({','.join(cols)}) values({','.join('?' * len(cols))})"
            jid = c.execute(q, list(cols.values())).lastrowid
            c.execute("commit")
            return jid

    def add_children(self, parent_id: int, entries: list[dict], subdir: str | None, source: str) -> list[int]:
        """Vloží položky playlistu na místo rodiče (mezi rodiče a další položku fronty)."""
        now = time.time()
        ids = []
        with self.conn() as c:
            c.execute("begin immediate")
            p = c.execute("select pos from jobs where id=?", (parent_id,)).fetchone()["pos"]
            nxt = c.execute("select min(pos) from jobs where pos>?", (p,)).fetchone()[0]
            hi = nxt if nxt is not None else p + 1
            n = len(entries)
            for i, e in enumerate(entries):
                pos = p + (hi - p) * (i + 1) / (n + 1)
                info = e.get("info")
                jid = c.execute(
                    "insert into jobs(url,title,status,kind,parent_id,pos,source,subdir,thumb_url,channel,duration,info,created_at,updated_at)"
                    " values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (e["url"], e.get("title"), "queued", "video", parent_id, pos, source, e.get("subdir") or subdir,
                     e.get("thumb_url"), e.get("channel"), e.get("duration"),
                     json.dumps(info, ensure_ascii=False) if info else None, now, now)).lastrowid
                ids.append(jid)
            c.execute("commit")
        return ids

    def get(self, jid: int) -> dict | None:
        with self.conn() as c:
            r = c.execute("select * from jobs where id=?", (jid,)).fetchone()
            return dict(r) if r else None

    def update(self, jid: int, **kw) -> None:
        if not kw:
            return
        kw["updated_at"] = time.time()
        if "info" in kw and not isinstance(kw["info"], (str, type(None))):
            kw["info"] = json.dumps(kw["info"], ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in kw)
        with self.conn() as c:
            c.execute(f"update jobs set {cols} where id=?", (*kw.values(), jid))

    def update_where(self, where: str, args: tuple, **kw) -> int:
        kw["updated_at"] = time.time()
        cols = ", ".join(f"{k}=?" for k in kw)
        with self.conn() as c:
            return c.execute(f"update jobs set {cols} where {where}", (*kw.values(), *args)).rowcount

    def query(self, sql: str, args=()) -> list[dict]:
        """Čtení. Spojení se drží na vlákno (cache stránek SQLite přežije mezi dotazy); bez transakce, takže nic nezůstane otevřené."""
        c = getattr(self._local, "reader", None)
        if c is None:
            c = self._open(reader=True)
            self._local.reader = c
        return [dict(r) for r in c.execute(sql, args).fetchall()]

    def queue(self) -> list[dict]:
        """Aktivní úlohy v pořadí fronty (včetně rodičů playlistů, které ještě mají aktivní děti)."""
        return self.query(
            "select * from jobs where status in ('new','probing','confirm','queued','running') "
            "or (status='expanded' and exists(select 1 from jobs c where c.parent_id=jobs.id "
            "and c.status in ('new','probing','confirm','queued','running'))) order by pos")

    @staticmethod
    def _history_where(q: str, status: str, days: int, sub: int = 0) -> tuple[str, list]:
        sql = " where status in ('done','failed','cancelled','skipped')"
        args: list = []
        if sub:
            sql += " and sub_id=? and hide_sub=0"
            args.append(sub)
        else:
            sql += " and hide_global=0"
        if status:
            sql += " and status=?"
            args.append(status)
        if q:
            sql += " and (title like ? or url like ? or channel like ?)"
            args += [f"%{q}%"] * 3
        if days:
            sql += " and coalesce(finished_at, updated_at) >= ?"
            args.append(time.time() - days * 86400)
        return sql, args

    def history(self, q: str = "", status: str = "", days: int = 0, limit: int = 300, offset: int = 0, sub: int = 0) -> list[dict]:
        where, args = self._history_where(q, status, days, sub)
        return self.query(f"select * from jobs{where} order by coalesce(finished_at, updated_at) desc, id desc limit ? offset ?",
                          args + [limit, offset])

    def history_count(self, q: str = "", status: str = "", days: int = 0, sub: int = 0) -> int:
        where, args = self._history_where(q, status, days, sub)
        return self.query(f"select count(*) n from jobs{where}", args)[0]["n"]

    def active_urls(self) -> set[str]:
        """Adresy, které jsou ve frontě nebo se stahují (jedním dotazem; pro hromadné kontroly duplicit)."""
        rows = self.query("select url from jobs where status in ('new','probing','confirm','queued','running') "
                          "or (status='expanded' and exists(select 1 from jobs c where c.parent_id=jobs.id "
                          "and c.status in ('new','probing','confirm','queued','running')))")
        return {r["url"] for r in rows}

    def find_active_url(self, url: str) -> dict | None:
        r = self.query("select * from jobs where url=? and status in ('new','probing','confirm','queued','running') limit 1", (url,))
        if r:
            return r[0]
        # už rozbalený playlist/kanál, jehož videa ještě čekají nebo se stahují
        r = self.query("select * from jobs where url=? and status='expanded' and exists(select 1 from jobs c where c.parent_id=jobs.id "
                       "and c.status in ('new','probing','confirm','queued','running')) limit 1", (url,))
        return r[0] if r else None

    def children(self, parent_id: int) -> list[dict]:
        return self.query("select * from jobs where parent_id=? order by pos", (parent_id,))

    def move(self, jid: int, before_id: int | None) -> None:
        """Přesune úlohu před úlohu before_id (None = na konec fronty). Děti playlistu se stěhují s rodičem a vejdou se do mezery
        před cílovou úlohou (jinak by se promíchaly s cizími); když je mezera mezi pozicemi příliš malá, pozice se přečíslují."""
        with self.conn() as c:
            c.execute("begin immediate")
            kids = c.execute("select id from jobs where parent_id=? order by pos", (jid,)).fetchall()
            for attempt in (0, 1):
                if before_id is None:
                    pos = (c.execute("select max(pos) from jobs").fetchone()[0] or 0) + 1
                    step = 1.0
                    break
                b = c.execute("select pos from jobs where id=?", (before_id,)).fetchone()["pos"]
                prev = c.execute("select max(pos) from jobs where pos<? and id<>? and parent_id is not ?", (b, jid, jid)).fetchone()[0]
                prev = prev if prev is not None else b - 1
                pos = (prev + b) / 2
                step = (b - pos) / (len(kids) + 1)
                if step > 1e-9 or attempt:                       # dost místa pro rodiče i děti
                    break
                for i, r in enumerate(c.execute("select id from jobs order by pos, id").fetchall(), 1):
                    c.execute("update jobs set pos=? where id=?", (float(i), r["id"]))
            c.execute("update jobs set pos=?, updated_at=? where id=?", (pos, time.time(), jid))
            for i, k in enumerate(kids):
                c.execute("update jobs set pos=? where id=?", (pos + (i + 1) * step, k["id"]))
            c.execute("commit")

    def recover(self) -> None:
        """Po pádu nebo restartu vrátí rozběhnuté úlohy zpět do fronty."""
        with self.conn() as c:
            # fáze (stage) patří jen běžící úloze; vrácená do fronty ji nesmí nést dál (GUI by ukazovalo „čeká/captcha“)
            c.execute("update jobs set status='queued', speed=null, eta=null, stage=null where status='running'")
            c.execute("update jobs set status='new', stage=null where status='probing'")

    def _remove(self, c, where: str, args: list, view: int, scope: str) -> int:
        """Odstraní záznamy z historie. scope 'both' = smazat úplně; 'here' = skrýt jen v zobrazené historii
        (view = 0 celková, jinak id odběru) a fyzicky smazat, až když už nejsou vidět nikde."""
        if scope == "both":
            n = c.execute(f"delete from jobs{where}", args).rowcount
        elif view:
            n = c.execute(f"delete from jobs{where} and hide_global=1", args).rowcount
            n += c.execute(f"update jobs set hide_sub=1{where}", args).rowcount
        else:
            n = c.execute(f"delete from jobs{where} and (sub_id is null or hide_sub=1)", args).rowcount
            n += c.execute(f"update jobs set hide_global=1{where}", args).rowcount
        c.execute("delete from jobs where status='expanded' and not exists(select 1 from jobs c where c.parent_id=jobs.id)")
        return n

    def delete_history(self, ids: list[int] | None = None, view: int = 0, scope: str = "here") -> int:
        with self.conn() as c:
            if ids:
                where = f" where id in ({','.join('?' * len(ids))}) and status in ('done','failed','cancelled','skipped')"
                return self._remove(c, where, list(ids), view, scope)
            where, args = self._history_where("", "", 0, view)
            return self._remove(c, where, args, view, scope)

    def delete_history_matching(self, q: str = "", status: str = "", days: int = 0, sub: int = 0, scope: str = "here") -> int:
        """Odstraní všechny záznamy historie odpovídající filtru (hledání, stav, období, odběr)."""
        where, args = self._history_where(q, status, days, sub)
        with self.conn() as c:
            return self._remove(c, where, args, sub, scope)

    def record_download(self, job: dict, ok: bool, phases: dict | None = None) -> None:
        """Zapíše dokončené stahování do statistik (nezávislé na historii)."""
        ts = job.get("finished_at") or time.time()
        secs = max(0.0, ts - job["started_at"]) if job.get("started_at") else None
        with self.conn() as c:
            ph = phases or {}
            c.execute("insert into downloads(job_id,ts,ok,bytes,secs,channel,site,source,method,sub_id,error_kind,t_dl,t_post,t_move) "
                      "values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (job["id"], ts, 1 if ok else 0, (job.get("filesize") or 0) if ok else 0, secs, job.get("channel"),
                       _site(job["url"]), job.get("source"), job.get("method"), job.get("sub_id"), job.get("error_kind"),
                       ph.get("dl"), ph.get("post"), ph.get("move")))

    def stats(self, t0: float, t1: float, tz_min: int = 0, sub: int = 0) -> dict:
        """Souhrn statistik za období <t0, t1) v časovém pásmu tz_min (minuty východně od UTC)."""
        w, a = " where ts>=? and ts<?", [t0, t1]
        if sub:
            w += " and sub_id=?"
            a.append(sub)
        q = lambda sql, extra=(): self.query(sql.replace("@W", w), [*a, *extra])  # noqa: E731
        k = q("select coalesce(sum(ok),0) done, coalesce(sum(1-ok),0) failed, coalesce(sum(bytes),0) bytes, "
              "coalesce(sum(case when ok=1 then secs end),0) secs, min(ts) first, max(ts) last from downloads@W")[0]
        span = t1 - t0
        fmt = "%Y-%m-%d %H:00" if span <= 2 * 86400 else "%Y-%m-%d" if span <= 100 * 86400 else "%Y-%m"
        off = int(tz_min) * 60
        series = q(f"select strftime('{fmt}', ts+{off}, 'unixepoch') b, sum(ok) n, coalesce(sum(bytes),0) bytes, sum(1-ok) failed "
                   "from downloads@W group by b order by b")

        def group(col: str, limit: int = 20):
            return q(f"select coalesce(nullif({col},''),'—') name, sum(ok) n, coalesce(sum(bytes),0) bytes, sum(1-ok) failed, max(sub_id) sub_id "
                     f"from downloads@W group by name having n>0 or failed>0 order by n desc, bytes desc limit {limit}")
        return {"done": k["done"], "failed": k["failed"], "bytes": k["bytes"], "secs": k["secs"], "first": k["first"], "last": k["last"],
                "phases": self.query("select coalesce(sum(t_dl),0) dl, coalesce(sum(t_post),0) post, coalesce(sum(t_move),0) move, "
                                   "count(t_dl) n from downloads" + w + " and ok=1", a)[0],
                "fmt": fmt, "series": series, "channels": group("channel", 50), "sources": group("source"),
                "methods": group("method"), "sites": group("site")}

    def stats_reset(self) -> int:
        with self.conn() as c:
            return c.execute("delete from downloads").rowcount

    def remap_paths(self, old: str, new: str, dry_run: bool = False) -> int:
        """Přepíše začátek cest stažených souborů (po přesunu na jiný počítač nebo svazek). Vrací počet záznamů."""
        old, new = old.rstrip("/"), new.rstrip("/")
        where, args = "filepath is not null and (filepath=? or substr(filepath,1,?)=?)", (old, len(old) + 1, old + "/")
        with self.conn() as c:
            if dry_run:
                return c.execute(f"select count(*) from jobs where {where}", args).fetchone()[0]
            return c.execute(f"update jobs set filepath=? || substr(filepath, ?) where {where}",
                             (new, len(old) + 1, *args)).rowcount

    def rename_refs(self, old: str, new: str) -> dict:
        """Po přejmenování složky přepíše cesty v úlohách (soubor, cílová složka) a v odběrech. Vrací počty změněných řádků."""
        old, new = old.rstrip("/"), new.rstrip("/")
        out = {}
        with self.conn() as c:
            for table, col in (("jobs", "filepath"), ("jobs", "target_dir"), ("subscriptions", "folder")):
                cond = f"{col} is not null and ({col}=? or substr({col},1,?)=?)"
                out[f"{table}.{col}"] = c.execute(f"update {table} set {col}=? || substr({col}, ?) where {cond}",
                                                  (new, len(old) + 1, old, len(old) + 1, old + "/")).rowcount
        return out

    def purge_older(self, days: int) -> int:
        try:
            days = float(days or 0)
        except (TypeError, ValueError):
            return 0
        if not days > 0:                                   # 0, záporná i neplatná hodnota = nemazat (záporná by smazala vše)
            return 0
        with self.conn() as c:
            n = c.execute("delete from jobs where status in ('done','failed','cancelled','skipped') and coalesce(finished_at,updated_at)<?",
                          (time.time() - days * 86400,)).rowcount
            # příznak „souhrn playlistu už odeslán“ (summary_<id rodiče>) je zbytečný, když rodič už neexistuje
            c.execute("delete from kv where key glob 'summary_[0-9]*' "
                      "and not exists(select 1 from jobs where jobs.id=cast(substr(kv.key, 9) as integer))")
            return n

    def stats_today(self) -> dict:
        start = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        r = self.query("select status, count(*) n, coalesce(sum(filesize),0) b from jobs where finished_at>=? group by +status", (start,))
        d = {x["status"]: x for x in r}
        return {"done": d.get("done", {}).get("n", 0), "failed": d.get("failed", {}).get("n", 0),
                "bytes": d.get("done", {}).get("b", 0)}

    # ------------------------------------------------------------ odběry
    def sub_add(self, url: str, folder: str, **fields) -> int:
        now = time.time()
        cols = {"url": url, "folder": folder, "created_at": now, "updated_at": now, **fields}
        for k in ("tabs", "seen_old", "pending", "config"):
            if k in cols and not isinstance(cols[k], (str, type(None))):
                cols[k] = json.dumps(cols[k], ensure_ascii=False)
        with self.conn() as c:
            return c.execute(f"insert into subscriptions({','.join(cols)}) values({','.join('?' * len(cols))})",
                             list(cols.values())).lastrowid

    def sub_get(self, sid: int) -> dict | None:
        r = self.query("select * from subscriptions where id=?", (sid,))
        return r[0] if r else None

    def sub_list(self) -> list[dict]:
        return self.query("select * from subscriptions order by lower(coalesce(title, url)), id")

    def sub_update(self, sid: int, **kw) -> None:
        if not kw:
            return
        kw["updated_at"] = time.time()
        for k in ("tabs", "seen_old", "pending", "config"):
            if k in kw and not isinstance(kw[k], (str, type(None))):
                kw[k] = json.dumps(kw[k], ensure_ascii=False)
        with self.conn() as c:
            c.execute(f"update subscriptions set {', '.join(f'{k}=?' for k in kw)} where id=?", (*kw.values(), sid))

    def sub_delete(self, sid: int, keep_history: bool = True) -> None:
        """Smaže odběr. Rozpracované a čekající úlohy odběru zruší; záznamy o hotových stahováních
        buď zůstanou v celkové historii (bez vazby na odběr), nebo se odstraní."""
        with self.conn() as c:
            c.execute("begin immediate")
            c.execute("update jobs set status='cancelled', finished_at=?, updated_at=? "
                      "where sub_id=? and status in ('new','probing','confirm','queued')", (time.time(), time.time(), sid))
            if keep_history:
                # záznamy skryté v celkové historii by po zrušení vazby nebyly vidět nikde → pryč
                c.execute("delete from jobs where sub_id=? and hide_global=1 and status in ('done','failed','cancelled','skipped')", (sid,))
                c.execute("update jobs set sub_id=null, hide_sub=0 where sub_id=?", (sid,))
            else:
                c.execute("delete from jobs where sub_id=? and status in ('done','failed','cancelled','skipped')", (sid,))
                c.execute("update jobs set sub_id=null, hide_sub=0, hide_global=0 where sub_id=?", (sid,))   # ještě běžící úloha doběhne bez odběru
            c.execute("delete from subscriptions where id=?", (sid,))
            c.execute("delete from kv where key=?", (f"sub_paused_jobs:{sid}",))   # seznam úloh pozastavených odběrem
            c.execute("commit")

    def sub_counts(self) -> dict[int, dict]:
        rows = self.query("select sub_id, status, count(*) n, coalesce(sum(filesize),0) b from jobs "
                          "where sub_id is not null group by sub_id, status")
        out: dict[int, dict] = {}
        for r in rows:
            d = out.setdefault(r["sub_id"], {"queued": 0, "running": 0, "done": 0, "failed": 0, "bytes": 0})
            if r["status"] in ("new", "probing", "confirm", "queued"):
                d["queued"] += r["n"]
            elif r["status"] == "running":
                d["running"] += r["n"]
            elif r["status"] in ("done", "failed"):
                d[r["status"]] += r["n"]
            if r["status"] == "done":
                d["bytes"] += r["b"]
        return out

    # ------------------------------------------------------------ kv
    def kv_get(self, key: str, default=None):
        with self.conn() as c:
            r = c.execute("select value from kv where key=?", (key,)).fetchone()
        if r is None:
            return default
        try:
            return json.loads(r["value"])
        except json.JSONDecodeError:
            return default

    def kv_set(self, key: str, value) -> None:
        with self.conn() as c:
            c.execute("insert into kv(key,value) values(?,?) on conflict(key) do update set value=excluded.value",
                      (key, json.dumps(value, ensure_ascii=False)))
