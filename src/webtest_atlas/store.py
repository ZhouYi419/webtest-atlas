"""持久化读取和登录的运行、步骤证据及中断结果。"""

import os
import sqlite3
import sys
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal


RUN_STORE_VERSION = 7


class RunStoreVersionError(sqlite3.DatabaseError):
    """报告实际读到的库版本，便于区分宿主版本不符与 SQLite 读写错误。"""

    def __init__(self, version: int):
        """只公开版本号和恢复方法，版本零也可能是无法识别的旧结构。"""
        self.version = version
        detail = f"本机运行库版本为 {version}，当前 Atlas 需要版本 {RUN_STORE_VERSION}。"
        if version == 0:
            detail += "运行库尚未就绪或结构无法识别。"
        super().__init__(detail + "请使用匹配版本的 DSH 宿主重新启动并发起任务。")


class SiteSelectionError(Exception):
    """保存可返回对话的站点定位结果，让用户补齐环境或明确改址。"""

    def __init__(self, status: str, site_name: str | None, reason: str, environments: list[str] | None = None,
                 *, url: str | None = None, targets: list[dict] | None = None):
        """返回当前请求的站名或网址及环境选项，使追问答复能够继续同一目标。"""
        super().__init__(reason)
        self.result: dict = {"status": status, "reason": reason}
        if site_name is not None:
            self.result["site_name"] = site_name
        if url is not None:
            self.result["url"] = url
        if environments is not None:
            self.result["environments"] = environments
        if targets is not None:
            self.result["targets"] = targets


def _utc_now() -> str:
    """为同一次运行和步骤生成可跨进程比较的 UTC 时间。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _windows_process_stamp(pid: int) -> str | None:
    """读取 Windows 活进程的创建时间，进程已结束时抛出 ProcessLookupError。"""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    # SYNCHRONIZE 检查退出状态，PROCESS_QUERY_LIMITED_INFORMATION 读取创建时间。
    handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)
    if not handle:
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER 表示此 PID 无对应进程。
            raise ProcessLookupError(pid)
        return None
    try:
        if kernel.WaitForSingleObject(handle, 0) == 0:  # 已退出的进程对象进入 signaled 状态。
            raise ProcessLookupError(pid)
        created, exited, system_time, user_time = (wintypes.FILETIME() for _ in range(4))
        if kernel.GetProcessTimes(handle, created, exited, system_time, user_time):
            return f"{created.dwHighDateTime:08x}{created.dwLowDateTime:08x}"
        return None
    finally:
        kernel.CloseHandle(handle)


def _process_stamp(pid: int) -> str | None:
    """返回可识别 PID 复用的标识，已退出时抛出异常，无法核实时返回空。"""
    if sys.platform == "win32":
        return _windows_process_stamp(pid)
    try:
        if sys.platform.startswith("linux"):
            # stat 的 comm 字段可含空格和右括号。尾括号之后是第 3 字段状态。
            stat = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
            if stat[0] in (b"Z", b"X"):
                raise ProcessLookupError(pid)
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            return f"{boot}:{int(stat[19])}"
        # 在没有受支持的创建时间接口的平台，只以已不存在的 PID 判定中断。
        os.kill(pid, 0)
    except FileNotFoundError:
        # /proc 本身也可能不可用，二次确认 PID，避免把未知状态误报为中断。
        try:
            os.kill(pid, 0)
        except PermissionError:
            return None
    except PermissionError:
        return None
    return None


def _owner_exited(pid: int, original_stamp: str | None) -> bool:
    """仅在证实原进程消失或 PID 已复用时允许结束其运行。"""
    try:
        current_stamp = _process_stamp(pid)
    except ProcessLookupError:
        return True
    return bool(original_stamp and current_stamp and current_stamp != original_stamp)


class Store:
    """按运行 ID 保存结果，保证状态和步骤在同一事务中可见。"""

    def __init__(self, db_path: Path, *, initialize: bool = True):
        """主宿主在同一事务中升级运行库和测试证据，私有卡只读已准备的库。"""
        self.db_path = Path(db_path)
        if not initialize:
            self.db_path.stat()
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction(mode="rwc") as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == RUN_STORE_VERSION:
                return
            if version == 6:
                self._add_function_tests(db)
                return
            if version == 5:
                self._add_query_tests(db)
                return
            if version in (2, 3, 4):
                if version == 2:
                    self._create_browser_tables(db)
                if version < 4:
                    self._add_login_choices(db)
                self._add_query_knowledge(db)
                return
            if version != 0 or db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                raise RunStoreVersionError(version)
            db.execute("""
                CREATE TABLE deployments (
                    deployment_id TEXT NOT NULL PRIMARY KEY,
                    entry_url TEXT NOT NULL,
                    environment TEXT NOT NULL,
                    UNIQUE (entry_url, environment)
                )
            """)
            db.execute("""
                CREATE TABLE site_entries (
                    site_name TEXT NOT NULL COLLATE NOCASE,
                    environment TEXT NOT NULL,
                    deployment_id TEXT NOT NULL UNIQUE REFERENCES deployments(deployment_id),
                    PRIMARY KEY (site_name, environment)
                )
            """)
            db.execute("""CREATE TABLE entry_environments (
                entry_url TEXT PRIMARY KEY NOT NULL,
                deployment_id TEXT NOT NULL UNIQUE REFERENCES deployments(deployment_id)
            )""")
            db.execute("""
                CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'read' CHECK (kind IN ('read','login')),
                    status TEXT NOT NULL CHECK (status IN
                        ('running','waiting','read','authenticated','blocked','error')),
                    reason TEXT NOT NULL,
                    title TEXT,
                    marker TEXT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    owner_pid INTEGER NOT NULL CHECK (owner_pid > 0),
                    owner_stamp TEXT,
                    target_key TEXT,
                    CHECK ((status IN ('running','waiting')) = (finished_at IS NULL)),
                    CHECK (kind = 'login' OR status NOT IN ('waiting','authenticated')),
                    CHECK (kind = 'read' OR status != 'read'),
                    CHECK (status = 'read' OR (title IS NULL AND marker IS NULL))
                )
            """)
            db.execute("""
                CREATE TABLE steps (
                    run_id TEXT NOT NULL REFERENCES runs(run_id),
                    seq INTEGER NOT NULL CHECK (seq >= 1),
                    status TEXT NOT NULL CHECK (status IN
                        ('running','waiting','read','authenticated','blocked','error')),
                    detail TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, seq),
                    CHECK ((seq = 1) = (status = 'running'))
                )
            """)
            db.execute("""
                CREATE UNIQUE INDEX runs_active_target ON runs (target_key)
                WHERE status IN ('running','waiting') AND target_key IS NOT NULL
            """)
            db.execute("""CREATE TABLE deployment_accounts (
                account_id TEXT PRIMARY KEY NOT NULL,
                deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id),
                number INTEGER NOT NULL CHECK (number > 0),
                username BLOB NOT NULL, credentials BLOB, session BLOB,
                revision INTEGER NOT NULL DEFAULT 0,
                UNIQUE(deployment_id, account_id), UNIQUE(deployment_id, number)
            )""")
            # 旧运行的详情地址、阶段和用途仍由 get_run 展示；新运行的执行状态归 browser_tasks。
            db.execute("""CREATE TABLE detail_tasks (
                run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id),
                deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id),
                detail_url TEXT NOT NULL, phase TEXT NOT NULL, purpose TEXT NOT NULL
            )""")
            self._create_browser_tables(db)
            self._add_login_choices(db)
            self._add_query_knowledge(db)

    @staticmethod
    def _create_browser_tables(db: sqlite3.Connection) -> None:
        """追加任务归属、受保护的临时浏览器连接和已验证的方法，保留原运行及步骤。"""
        db.execute("""CREATE TABLE browser_entries (
            entry_key TEXT PRIMARY KEY NOT NULL, address BLOB NOT NULL)""")
        db.execute("""CREATE TABLE browser_tasks (
            run_id TEXT PRIMARY KEY NOT NULL REFERENCES runs(run_id),
            deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id), session_id TEXT,
            phase TEXT NOT NULL CHECK(phase IN ('opening','active','acting','input','ready','manual','done')),
            handle BLOB, observation BLOB, private_fields BLOB, identity BLOB,
            account_id TEXT, account_number INTEGER, revision INTEGER, new_account INTEGER NOT NULL,
            login_origin TEXT, need_password INTEGER NOT NULL DEFAULT 0,
            used_identity INTEGER NOT NULL DEFAULT 0, authenticated INTEGER NOT NULL DEFAULT 0, outcome TEXT,
            actor_pid INTEGER, actor_stamp TEXT, claim_token TEXT, actions TEXT NOT NULL DEFAULT '[]',
            FOREIGN KEY(deployment_id,account_id) REFERENCES deployment_accounts(deployment_id,account_id))""")
        db.execute("CREATE INDEX browser_session_input ON browser_tasks(session_id,phase)")
        db.execute("""CREATE TABLE query_methods (
            source_run TEXT PRIMARY KEY NOT NULL REFERENCES browser_tasks(run_id),
            deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id), account_id TEXT,
            method TEXT NOT NULL, actions TEXT NOT NULL, verified_at TEXT NOT NULL,
            FOREIGN KEY(deployment_id,account_id) REFERENCES deployment_accounts(deployment_id,account_id))""")
        db.execute("CREATE INDEX query_methods_scope ON query_methods(deployment_id,account_id,verified_at)")

    @staticmethod
    def _add_login_choices(db: sqlite3.Connection) -> None:
        """给当前运行和账号追加登录选择；已有账号的成功方式保留未知，历史步骤和密文原样保留。"""
        from .private_account_refs import create_account_refs
        create_account_refs(db)
        db.execute("ALTER TABLE deployment_accounts ADD COLUMN alias BLOB")
        db.execute("ALTER TABLE deployment_accounts ADD COLUMN last_method TEXT CHECK(last_method IN ('password','verification_code'))")
        db.execute("ALTER TABLE deployment_accounts ADD COLUMN last_verified TEXT")
        db.execute("ALTER TABLE deployment_accounts ADD COLUMN last_run TEXT REFERENCES runs(run_id)")
        db.execute("ALTER TABLE browser_tasks ADD COLUMN requested_method TEXT")
        db.execute("ALTER TABLE browser_tasks ADD COLUMN selected_method TEXT")
        db.execute("ALTER TABLE browser_tasks ADD COLUMN executed_method TEXT")
        db.execute("ALTER TABLE browser_tasks ADD COLUMN requested_label BLOB")
        db.execute("ALTER TABLE browser_tasks ADD COLUMN restored INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def _add_query_knowledge(db: sqlite3.Connection) -> None:
        """保留老版本的方法与来源，再统一追加查询断言和规则归属。"""
        from .query_knowledge import create_tables, migrate_legacy_methods

        create_tables(db)
        migrate_legacy_methods(db)
        Store._add_query_tests(db)

    @staticmethod
    def _add_query_tests(db: sqlite3.Connection) -> None:
        """旧规则仍按原操作分组。计划为空值的历史任务不会被判作测试。"""
        for table, definitions in (
            ("exploration_runs", ("test_plan TEXT", "test_context BLOB")),
            ("knowledge_expectations", ("rule_key TEXT NOT NULL DEFAULT ''", "rule_json TEXT")),
        ):
            fields = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
            for definition in definitions:
                if definition.split()[0] not in fields:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        db.execute("""CREATE TABLE IF NOT EXISTS query_results (
            run_id TEXT NOT NULL, step INTEGER NOT NULL, scenario INTEGER NOT NULL CHECK(scenario > 0),
            verdict TEXT NOT NULL CHECK(verdict IN ('passed','failed','blocked','error','undetermined')),
            evidence TEXT NOT NULL, screenshot TEXT, reassesses INTEGER,
            PRIMARY KEY(run_id,step),
            FOREIGN KEY(run_id,step) REFERENCES steps(run_id,seq),
            FOREIGN KEY(run_id,reassesses) REFERENCES query_results(run_id,step))""")
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS query_result_original
                   ON query_results(run_id,scenario) WHERE reassesses IS NULL""")
        Store._add_function_tests(db)

    @staticmethod
    def _add_function_tests(db: sqlite3.Connection) -> None:
        """第七版单独保留测试对象授权和恢复材料。中断清理浏览器时仍能按运行号找到未核实的写入。"""
        db.execute("""CREATE TABLE IF NOT EXISTS functional_runs (
            run_id TEXT PRIMARY KEY REFERENCES browser_tasks(run_id),
            scope_key TEXT NOT NULL, scope BLOB NOT NULL, baseline BLOB,
            permission TEXT NOT NULL CHECK(permission IN ('ask','readonly','once','remembered')),
            recovery TEXT NOT NULL DEFAULT 'untouched' CHECK(recovery IN
                ('untouched','pending','unchanged','restored','conflict','failed','residue')),
            active_case INTEGER, recovery_note TEXT NOT NULL DEFAULT '')""")
        db.execute("""CREATE TABLE IF NOT EXISTS test_grants (
            scope_key TEXT PRIMARY KEY NOT NULL, deployment_id TEXT NOT NULL REFERENCES deployments(deployment_id),
            source_run TEXT NOT NULL REFERENCES functional_runs(run_id), approved_at TEXT NOT NULL, display BLOB NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS test_report_views (
            session_id TEXT NOT NULL, turn_start INTEGER NOT NULL CHECK(turn_start>=0),
            run_id TEXT NOT NULL REFERENCES browser_tasks(run_id), PRIMARY KEY(session_id,turn_start,run_id))""")
        db.execute(f"PRAGMA user_version = {RUN_STORE_VERSION}")

    @contextmanager
    def _transaction(self, *, mode: Literal["ro", "rw", "rwc"] = "rw") -> Iterator[sqlite3.Connection]:
        """只读连接不抢写锁；业务读写仅用已就绪的库，建库和升级只在初始化事务中进行。"""
        uri = self.db_path.absolute().as_uri() + "?mode=" + mode
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            with db:
                db.execute("BEGIN" if mode == "ro" else "BEGIN IMMEDIATE")
                if mode != "rwc":
                    version = db.execute("PRAGMA user_version").fetchone()[0]
                    if version != RUN_STORE_VERSION:
                        raise RunStoreVersionError(version)
                yield db

    def begin_read(self, target_key: str | None) -> tuple[str, bool]:
        """复用已配置首页的进行中读取，返回运行 ID 和本次是否应实际执行。"""
        with self._transaction() as db:
            return self._begin(db, "read", target_key, "已收到示例页读取请求。")

    def begin_login(self, owner_pid: int | None = None) -> tuple[str, bool]:
        """单环境内复用正在执行或等待人工的登录，避免重复提交密码。"""
        with self._transaction() as db:
            return self._begin(db, "login", "login_site", "已收到登录请求，正在核对配置与受保护页面。", owner_pid)

    def begin_site_read(self, entry_url: str, environment: str | None = None) -> tuple[str, bool]:
        """在登记运行的同一事务中按完整入口找回当前部署，环境未知时才建立匿名归属。"""
        with self._transaction() as db:
            deployment = self._resolve_entry(db, entry_url, environment)
            return self._begin_site(db, deployment["deployment_id"])

    def prepare_named_read(
        self, site_name: str, environment: str | None = None, entry_url: str | None = None,
    ) -> tuple[str, bool, str]:
        """定位或首次登记名称和环境，在同一事务中领取实际地址的读取运行。"""
        with self._transaction() as db:
            current = self._find_site(db, site_name, environment, entry_url)
            if current is None:
                if entry_url is None:
                    raise SiteSelectionError("not_found", site_name, "没有找到这个站点配置，请提供站点地址和环境。")
                deployment_id = self._bind_site(db, site_name, environment, entry_url)["deployment_id"]
            else:
                if entry_url is not None and entry_url != current["entry_url"]:
                    raise SiteSelectionError("conflict", site_name, "此站点环境已配置其他地址。如需改址，请明确要求更新。")
                entry_url = current["entry_url"]
                deployment_id = current["deployment_id"]
            run_id, execute = self._begin_site(db, deployment_id)
            return run_id, execute, entry_url

    def update_site_address(self, site_name: str, environment: str | None, entry_url: str) -> dict:
        """只修改选定站点的当前部署引用，旧运行和执行中的浏览器继续使用原地址。"""
        with self._transaction() as db:
            current = self._find_site(db, site_name, environment)
            if current is None:
                raise SiteSelectionError("not_found", site_name, "没有找到可更新的站点配置，请核对名称和环境。")
            if current["entry_url"] != entry_url:
                # 旧入口退出可发现清单，部署及历史仍按原 ID 保留；新址冲突时一并回滚。
                db.execute("DELETE FROM site_entries WHERE deployment_id=?", (current["deployment_id"],))
                db.execute("DELETE FROM entry_environments WHERE deployment_id=?", (current["deployment_id"],))
                target = self._bind_site(db, current["site_name"], current["environment"], entry_url)
            else:
                target = current
            return {"status": "updated", "site_name": current["site_name"], "environment": target["environment"],
                    "previous_url": current["entry_url"], "entry_url": entry_url}

    @staticmethod
    def _current_entry(db: sqlite3.Connection, entry_url: str) -> sqlite3.Row | None:
        """只按完整网址读取当前确认的部署，匿名观察本身不会建立这个关联。"""
        return db.execute("""SELECT d.* FROM entry_environments e JOIN deployments d USING(deployment_id)
                             WHERE e.entry_url=?""", (entry_url,)).fetchone()

    def _find_site(
        self, db: sqlite3.Connection, site_name: str, environment: str | None, known_url: str | None = None,
    ) -> sqlite3.Row | None:
        """按站名和环境查配置；已给出的完整网址可定位同名站点的具体环境。"""
        if known_url and not environment:
            current = self._current_entry(db, known_url)
            if current:
                environment = current["environment"]
        rows = db.execute("""SELECT s.site_name,d.* FROM site_entries s JOIN deployments d USING(deployment_id)
            LEFT JOIN entry_environments e ON e.entry_url=d.entry_url
            WHERE s.site_name=? AND (e.deployment_id=d.deployment_id OR (e.entry_url IS NULL AND d.environment='未指定'))
            ORDER BY s.environment""", (site_name,)).fetchall()
        if environment:
            requested = [row for row in rows if row["environment"] == environment]
            if requested or environment != "未指定":
                rows = requested
        matches = [row for row in rows if row["entry_url"] == known_url] or rows
        if len(matches) > 1:
            raise SiteSelectionError("ambiguous", site_name, "这个站点有多个环境，请选择本次使用的环境。",
                                     [row["environment"] for row in matches], url=known_url)
        return matches[0] if matches else None

    def _resolve_entry(self, db: sqlite3.Connection, entry_url: str, environment: str | None,
                       site_name: str | None = None, *, login: bool = False, request_url: str | None = None) -> sqlite3.Row:
        """按当前网址归属分配部署，只在尚未确认环境的登录请求中要求补选。"""
        current = self._current_entry(db, entry_url)
        # 改址只撤下当前登记。再次点名旧 URL 时仍认得已确认的环境和原来的部署。
        known = current or db.execute("""SELECT * FROM deployments WHERE entry_url=? AND environment!='未指定'""",
                                      (entry_url,)).fetchone()
        if known:
            if environment in (None, "未指定", known["environment"]):
                if current or not site_name:
                    return known
                environment = known["environment"]
            elif known["environment"] != "未指定":
                raise SiteSelectionError("conflict", site_name,
                                         f"这个完整入口已登记为{known['environment']}，请核对环境或提供对应地址。", url=entry_url)
        elif login and environment is None:
            raise SiteSelectionError("needs_environment", site_name, "请为本次登录选择环境，也可以填写环境名称或选择未指定。",
                                     ["生产环境", "测试环境", "开发环境", "预发环境", "未指定"], url=request_url or entry_url)

        label = environment or "未指定"
        # 匿名观察可以重复使用未指定部署。给入口指定真实环境时，另建部署以隔离两个环境的账号。
        row = db.execute("SELECT * FROM deployments WHERE entry_url=? AND environment=?", (entry_url, label)).fetchone()
        if row is None:
            row = db.execute("INSERT INTO deployments (deployment_id,entry_url,environment) VALUES(?,?,?) RETURNING *",
                             (str(uuid.uuid4()), entry_url, label)).fetchone()
        if label == "未指定" and not login:
            return row

        db.execute("""INSERT INTO entry_environments(entry_url,deployment_id) VALUES(?,?)
                      ON CONFLICT(entry_url) DO UPDATE SET deployment_id=excluded.deployment_id""",
                   (entry_url, row["deployment_id"]))
        if label != "未指定":
            # 此网址的未指定站名随当前归属补全；若同名环境已指向别处，整笔事务回滚。
            try:
                db.execute("""UPDATE site_entries SET environment=?, deployment_id=?
                              WHERE deployment_id=(SELECT deployment_id FROM deployments
                                                   WHERE entry_url=? AND environment='未指定')""",
                           (label, row["deployment_id"], entry_url))
            except sqlite3.IntegrityError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                    raise
                raise SiteSelectionError("conflict", site_name, "此站点环境已配置其他地址。如需改址，请明确要求更新。") from None
        return row

    def _bind_site(self, db: sqlite3.Connection, site_name: str, environment: str | None, entry_url: str,
                   *, login: bool = False) -> sqlite3.Row:
        """在同一事务中确定网址归属并登记站名，拒绝占用其他名称或已登记的站点环境。"""
        target = self._resolve_entry(db, entry_url, environment, site_name, login=login)
        occupied = db.execute("SELECT site_name FROM site_entries WHERE deployment_id=? AND site_name!=?",
                              (target["deployment_id"], site_name)).fetchone()
        if occupied:
            raise SiteSelectionError("conflict", site_name, "此地址和环境已绑定到另一个站点名称，请核对地址。")
        current = db.execute("SELECT deployment_id FROM site_entries WHERE site_name=? AND environment=?",
                             (site_name, target["environment"])).fetchone()
        if current and current["deployment_id"] != target["deployment_id"]:
            raise SiteSelectionError("conflict", site_name, "此站点环境已配置其他地址。如需改址，请明确要求更新。")
        if not current:
            db.execute("INSERT INTO site_entries (site_name,environment,deployment_id) VALUES(?,?,?)",
                       (site_name, target["environment"], target["deployment_id"]))
        return target

    def _begin_site(self, db: sqlite3.Connection, deployment_id: str) -> tuple[str, bool]:
        """按实际部署领取站点读取，使名称调用和直接给地址的调用共享同一活跃运行。"""
        return self._begin(db, "read", deployment_id, "已收到站点入口，正在用 Chromium 打开页面。")

    def _begin(
        self, db: sqlite3.Connection, kind: str, target_key: str | None, detail: str, owner_pid: int | None = None,
    ) -> tuple[str, bool]:
        """在调用方事务中检查已有执行者，并一并写入运行和开始步骤。"""
        if target_key is not None:
            owner = db.execute(
                """SELECT run_id, kind, owner_pid, owner_stamp FROM runs
                   WHERE target_key = ? AND status IN ('running','waiting')""",
                (target_key,),
            ).fetchone()
            if owner is not None and not self._recover_interruption(db, owner):
                return owner["run_id"], False
        run_id = str(uuid.uuid4())
        pid = owner_pid or os.getpid()
        now = _utc_now()
        db.execute(
            """INSERT INTO runs
                   (run_id, kind, status, reason, started_at, owner_pid, owner_stamp, target_key)
               VALUES (?, ?, 'running', ?, ?, ?, ?, ?)""",
            (run_id, kind, detail, now, pid, _process_stamp(pid), target_key),
        )
        db.execute(
            """INSERT INTO steps (run_id, seq, status, detail, recorded_at)
               VALUES (?, 1, 'running', ?, ?)""",
            (run_id, detail, now),
        )
        return run_id, True

    def wait_for_user(self, run_id: str) -> None:
        """将本次登录标为等待人工，同步写入用户在 Chromium 中继续的提示。"""
        detail = "请在已打开的 Chromium 窗口完成站点验证，完成后会自动继续。可用此运行 ID 查询结果。"
        now = _utc_now()
        with self._transaction() as db:
            result = db.execute(
                """UPDATE runs SET status = 'waiting', reason = ?
                   WHERE run_id = ? AND kind = 'login' AND status = 'running'""", (detail, run_id),
            )
            if result.rowcount:
                self._step(db, run_id, "waiting", detail, now)

    @staticmethod
    def _step(db: sqlite3.Connection, run_id: str, status: str, detail: str, now: str) -> int:
        """在写事务中追加连续步骤并返回序号，供知识与用户预期绑定证据。"""
        return db.execute("""
            INSERT INTO steps (run_id, seq, status, detail, recorded_at)
            SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ? FROM steps WHERE run_id = ?
            RETURNING seq
        """, (run_id, status, detail, now, run_id)).fetchone()[0]

    @staticmethod
    def _finish(
        db: sqlite3.Connection, run_id: str, status: str, reason: str,
        title: str | None, marker: str | None,
    ) -> None:
        """在同一事务中补齐首次终态和结束步骤，重复回调保留原结果。"""
        now = _utc_now()
        result = db.execute(
            """UPDATE runs SET status = ?, reason = ?, title = ?, marker = ?, finished_at = ?
               WHERE run_id = ? AND status IN ('running','waiting')""",
            (status, reason, title, marker, now, run_id),
        )
        if result.rowcount:
            Store._step(db, run_id, status, reason, now)
        elif db.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is None:
            raise KeyError(run_id)

    def finish(
        self, run_id: str, status: str, reason: str,
        title: str | None = None, marker: str | None = None,
    ) -> None:
        """结束指定运行，只接收业务层给出的结论、脱敏原因与页面观察值。"""
        if status not in {"read", "authenticated", "blocked", "error"}:
            raise ValueError("无效的运行终态。")
        with self._transaction() as db:
            self._finish(db, run_id, status, reason, title, marker)

    @staticmethod
    def release_restored(db, run):
        """已恢复或未写入的业务任务不保留原值。未决操作须在重启后仍可追查。"""
        db.execute("""UPDATE functional_runs SET baseline=NULL WHERE run_id=?
                   AND recovery NOT IN ('pending','conflict','failed')""", (run,))

    def _recover_interruption(self, db: sqlite3.Connection, owner: sqlite3.Row, *, orphans=None) -> bool:
        """结清已中断运行，保留活跃进程及可能已经生效的写入恢复点。"""
        run_id = owner["run_id"]
        exploration = db.execute("""SELECT host_pid,host_stamp,test_plan FROM exploration_runs
                                 WHERE run_id=? AND (mode='explore' OR test_plan IS NOT NULL)""",
                                 (run_id,)).fetchone()
        browser_exited = _owner_exited(owner["owner_pid"], owner["owner_stamp"])
        host_exited = exploration and exploration["host_pid"] and _owner_exited(exploration["host_pid"], exploration["host_stamp"])
        if not browser_exited and not host_exited:
            return False
        action = "登录" if owner["kind"] == "login" else "读取"
        reason = f"{action}进程已中断。请重新发起{action}。"
        if exploration:
            if host_exited and not browser_exited and orphans is not None:
                # 先保留私有连接，事务提交后再关窗口，避免持有写锁等待浏览器退出。
                from .site_config import _unseal
                task = db.execute("SELECT handle FROM browser_tasks WHERE run_id=?", (run_id,)).fetchone()
                if task and task["handle"]:
                    orphans.append(_unseal(task["handle"], run_id + "/browser"))
            db.execute("UPDATE exploration_runs SET stop_reason='interrupted',test_context=NULL WHERE run_id=?", (run_id,))
            self.release_restored(db, run_id)
            reason = ("查询测试已中断，可按本次编号查看已核实的场景和未完成项。" if exploration["test_plan"] is not None
                      else "探索进程已中断。已保存当前发现，可从本次记录继续。")
            recovery = db.execute("SELECT recovery,active_case FROM functional_runs WHERE run_id=?", (run_id,)).fetchone()
            if recovery:
                reason = "功能测试已中断，已保存已执行用例。"
                if recovery["active_case"]:
                    reason += f"用例 {recovery['active_case']} 存在待核实变更，请先核实原对象，禁止重发。"
        self._finish(db, run_id, "error", reason, None, None)
        db.execute("UPDATE detail_tasks SET phase='done' WHERE run_id=?", (run_id,))
        db.execute("""UPDATE browser_tasks SET phase='done',handle=NULL,identity=NULL,private_fields=NULL,
                   observation=NULL,outcome=CASE WHEN ? THEN 'interrupted' ELSE outcome END WHERE run_id=?""",
                   (bool(exploration), run_id,))
        return True

    def get(self, run_id: str) -> dict | None:
        """按 ID 读取有序证据。测试结案与回查使用同一次读取的判定和真实步骤，不访问旧页面。"""
        from .query_knowledge import exploration_progress
        orphans = []
        with self._transaction() as db:
            owner = db.execute(
                "SELECT run_id, kind, status, owner_pid, owner_stamp FROM runs WHERE run_id = ?", (run_id,),
            ).fetchone()
            if owner is None:
                return None
            if owner["status"] in {"running", "waiting"}:
                self._recover_interruption(db, owner, orphans=orphans)
            row = db.execute(
                """SELECT r.run_id, r.kind, r.status, r.reason, r.title, r.marker, r.started_at, r.finished_at,
                          d.deployment_id, d.entry_url, d.environment
                   FROM runs r LEFT JOIN detail_tasks t ON t.run_id = r.run_id
                   LEFT JOIN browser_tasks b ON b.run_id = r.run_id
                   LEFT JOIN deployments d ON d.deployment_id = COALESCE(b.deployment_id, t.deployment_id, r.target_key)
                   WHERE r.run_id = ?""",
                (run_id,),
            ).fetchone()
            steps = db.execute(
                "SELECT seq, status, detail, recorded_at FROM steps WHERE run_id = ? ORDER BY seq",
                (run_id,),
            ).fetchall()
            task = db.execute("SELECT detail_url, phase, purpose FROM detail_tasks WHERE run_id=?", (run_id,)).fetchone()
            browser = db.execute("SELECT phase,authenticated,outcome FROM browser_tasks WHERE run_id=?", (run_id,)).fetchone()
            exploration = exploration_progress(db, run_id) if browser else None
            if browser:
                from .query_testing import test_report
                report = test_report(db, run_id)
        if orphans:
            from .agent_browser import close_browser
            for handle in orphans:
                close_browser(handle)
        record = dict(row)
        deployment = {key: record.pop(key) for key in ("deployment_id", "entry_url", "environment")}
        if deployment["deployment_id"] is not None:
            record["deployment"] = deployment
        if task:
            record.update(kind=task["purpose"], needs_account_input=task["phase"] == "input")
            key = "detail_url" if task["purpose"] == "detail" else "target_url"
            record[key] = task["detail_url"]
        if browser:
            record.update(kind="browser_task", needs_account_input=browser["phase"] == "input",
                          authenticated=bool(browser["authenticated"]), outcome=browser["outcome"])
        if exploration:
            record["exploration"] = exploration
        record["steps"] = [dict(step) for step in steps]
        if browser and report:
            from .query_report import build_report, overview

            record["test"] = report
            report["overview"] = overview(report, record["steps"])
            report["report_text"] = build_report({**report, "run_id": run_id}, record["steps"])
        return record
