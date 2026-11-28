# -*- coding: utf-8 -*-
"""目标驱动课程生成统一异步服务（2026-11-17 M2，R10 裁定：带/不带资料一律异步）。

设计权威源：docs/superpowers/specs/2026-11-17-material-goal-learning-design.md §5.1/§5.2
- 模式同 error_analyze：TaskRegistry 内存任务表 + daemon 线程 + 前端轮询；
- 阶段（进度条分真实阶段）：convert（等临时资料转好）→ toc（超预算时建目录，R5）→
  generate（课程结构）→ audit（严格档对账+续生成，R8）→ save（落库+转正）→ done；
- 自动路由（R1/R4）：@资料总字数 ≤ config.MATERIAL_INJECT_BUDGET → 全塞（路线 A）；
  超预算 → 清单配对（路线 C，课文带 toc_refs 配对清单编号，课文/题包生成时按号挂摘录）；
- 失败纪律：不合格不落脏 goal 行（LLM 输出不可信原则）；临时资料失败 discard、
  成功 promote（R2 裁定）；
- 后台线程 LLM 必须显式 uid 计费（微课 S-1 口径：无请求上下文不得走不计费 legacy 路径）；
- 线程不触碰 Flask g / 请求上下文，user_id 全显式传参（同 material_service 口径）。
"""
from __future__ import annotations

import json
import threading
import time

import config
import credits_service as cr
from logger_module import debug_logger as log
from services import course_service as cs
from services import material_service as mats
from services.task_registry import TaskRegistry

PERSONAL = "__personal__"          # 个人学习空间哨兵（R3：目标不归属学科，不进学科统计）
FOCUS_MODES = ("strict", "point", "extend")
# 时长/形态（2026-11-24 用户裁定：小时档位→分钟自由输入 + 单节课/体系化二选一）
MAX_STUDY_MINUTES = 200 * 60          # 沿用原 200h 上限，控件外的入参一律拒
MIN_STUDY_MINUTES = 15                # 课文最小档位 15 分钟，再短拆不出合规结构
MIN_SYSTEM_MINUTES = 60               # 不满 1 小时只支持单节课（=60 可选体系化）
KINDS = ("", "single", "system")      # 入参口径；归一后存库 ''=体系化 / single=单节课
AUDIT_ROUNDS = 2                   # 严格档对账不满续生成上限（R8：最多 2 轮，仍不满接受+明示）
AUDIT_CAP = cs.EXT_MODULE_MAX * cs.LESSON_MAX * AUDIT_ROUNDS   # 32，两轮续生成理论承载上限；
# 非 strict+exam 缺口超此值熔断直接落 gaps（Major-4：防几十轮无效烧积分）
_CONVERT_WAIT_S = 600              # 临时附件转换等待上限（PDF OCR 大文件留足余量）
_RAMP_EVERY_S = 12.0               # 进度缓爬心跳周期（测试可 monkeypatch 加速）

_reg = TaskRegistry()


def _db():
    from routes_knowledge import get_kms
    return get_kms().db_manager.get_connection()


def validate_params(user_id: str, body: dict) -> dict:
    """POST /api/course/goals 入参校验归一（ValueError→路由 400）。

    返回 {subject, subject_disp, goal_text, study_minutes, course_kind, focus_mode,
    material_ids, temp_ids}。
    subject_disp 为提示词展示名（__personal__ 换成「个人学习」，禁把内部哨兵喂给模型）。
    时长/形态规则（2026-11-24 裁定）：分钟自由输入（0=不限定）；<60 分钟只能单节课，
    ≥60 两种都行；未显式选形态时按时长自动判（<60 归 single，否则体系化）。
    老入参 study_hours（小时）兼容：无 study_minutes 时按 ×60 折算。
    """
    subject = str(body.get("subject_name") or "").strip()
    goal_text = str(body.get("goal_text") or "").strip()
    if not subject:
        raise ValueError("subject_name 不能为空")
    if len(goal_text) < 4:
        raise ValueError("goal_text 至少 4 个字")
    try:
        minutes = int(body.get("study_minutes") or 0)
        if not minutes and body.get("study_hours"):
            minutes = int(body["study_hours"]) * 60
    except (TypeError, ValueError):
        raise ValueError("study_minutes 须为整数")
    if minutes < 0 or minutes > MAX_STUDY_MINUTES:
        raise ValueError(f"学习时长须在 0~{MAX_STUDY_MINUTES} 分钟之间")
    if minutes and minutes < MIN_STUDY_MINUTES:
        raise ValueError(f"学习时长最短 {MIN_STUDY_MINUTES} 分钟")
    kind = str(body.get("course_kind") or "").strip()
    if kind not in KINDS:
        raise ValueError("course_kind 只支持 single/system")
    if kind == "system":
        if 0 < minutes < MIN_SYSTEM_MINUTES:
            raise ValueError("不满 1 小时只支持单节课")
        kind = ""
    elif kind == "single":
        if not minutes:
            raise ValueError("单节课需要先设定学习时长")
        if minutes > cs.SINGLE_MAX_MINUTES:
            raise ValueError(f"单节课最长 {cs.SINGLE_MAX_MINUTES} 分钟，更久请选体系化课程")
    elif 0 < minutes < MIN_SYSTEM_MINUTES:
        kind = cs.KIND_SINGLE          # 未选形态：不足 1 小时自动按单节课
    mode = str(body.get("focus_mode") or "").strip()
    if mode and mode not in FOCUS_MODES:
        raise ValueError("focus_mode 只支持 strict/point/extend")
    try:
        ids = [int(x) for x in (body.get("material_ids") or [])]
        temps = [int(x) for x in (body.get("temp_uploads") or [])]
    except (TypeError, ValueError):
        raise ValueError("material_ids/temp_uploads 须为 id 列表")
    if not ids and not temps:
        mode = ""              # 无资料 → 档位强制空，行为与一期完全一致（§5.2）
    for mid in ids:
        m = mats.get_material(mid, str(user_id))
        if not m:
            raise ValueError(f"资料 #{mid} 不存在")
        if m["status"] != "ready":
            raise ValueError(f"资料「{m['title']}」尚未就绪（{m['status']}），请转换完成后再选")
    for mid in temps:
        m = mats.get_material(mid, str(user_id))
        if not m:
            raise ValueError(f"临时附件 #{mid} 不存在")
        if m["status"] == "failed":
            raise ValueError(f"附件「{m['title']}」转换失败，请重新上传")
    return {"subject": subject,
            "subject_disp": "个人学习" if subject == PERSONAL else subject,
            "goal_text": goal_text, "study_minutes": minutes, "course_kind": kind,
            "focus_mode": mode,
            "material_ids": ids, "temp_ids": temps}


def start_generation(user_id: str, p: dict) -> str:
    """受理生成任务（学科建档等副作用须由路由层在调用前完成）。返回 task_id。"""
    task_id = _reg.create(str(user_id))
    t = threading.Thread(target=_run, args=(task_id, str(user_id), p),
                         daemon=True, name=f"goal-gen-{task_id}")
    t.start()
    return task_id


def get_task(task_id: str, user_id: str):
    """任务读取（非发起者视同不存在；终态 TTL 内可重复读，同 error_analyze 口径）。"""
    return _reg.get(task_id, str(user_id))


class _Ramp:
    """阶段等待期的定时缓爬心跳（2026-11-18 用户裁定：卡 15% 九分钟纹丝
    不动看着像死机——目录提取阶段让 pct 按时间缓慢前进，至少看得见在动）。

    规则：pct 单调不降、封顶 hi（不越进下一阶段真值）；frac(0~1) 按真实
    分片进度即时跳位；update 同时续 TaskRegistry TTL，长等待不被回收；
    with 语法保证退出即停线程。"""

    def __init__(self, task_id: str, lo: int, hi: int, every: float = None):
        self.task_id, self.lo, self.hi = task_id, lo, hi
        self._pct = lo
        self._every = float(every) if every else _RAMP_EVERY_S
        self._stop = threading.Event()
        self._t = None
        self._mut = threading.Lock()   # 缓爬线程与 frac 跳位并发写 pct 的互斥

    def start(self):
        self._t = threading.Thread(target=self._loop, daemon=True,
                                   name=f"goal-ramp-{self.task_id}")
        self._t.start()

    def _loop(self):
        while not self._stop.wait(self._every):
            self._set(self._pct + 1)

    def frac(self, f):
        """真实进度跳位（0~1）：按片完成、多资料折算都在调用方算好。"""
        try:
            f = max(0.0, min(1.0, float(f)))
        except (TypeError, ValueError):
            return
        self._set(self.lo + round((self.hi - self.lo) * f))

    def _set(self, v: int):
        v = max(self.lo, min(self.hi, int(v)))
        with self._mut:
            if v <= self._pct:
                return
            self._pct = v
            _reg.update(self.task_id, pct=v)   # 只动 pct，不碰 stage

    def stop(self):
        # join 回收线程（评审 Minor-1）：不等则末次 _set 可能落在主线程
        # 写下一阶段 pct 之后，把进度短暂回退；线程体只加锁写字典，join 微秒级
        self._stop.set()
        if self._t is not None:
            self._t.join(timeout=self._every + 1.0)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False


def _wait_temp_ready(temp_ids, user_id, beat=None) -> None:
    """临时附件等待转换就绪（即传即转的收尾；failed/超时抛 RuntimeError）。

    beat: 可选心跳回调，每轮等待前调用（长等待续期任务 TTL，评审修R4）。"""
    deadline = time.time() + _CONVERT_WAIT_S
    pending = set(temp_ids)
    while pending:
        for mid in list(pending):
            m = mats.get_material(mid, user_id)
            if not m:
                raise RuntimeError(f"临时附件 #{mid} 已丢失")
            if m["status"] == "failed":
                raise RuntimeError(f"临时附件「{m['title']}」转换失败：{m['error'] or '未知原因'}")
            if m["status"] == "ready":
                pending.discard(mid)
        if not pending or time.time() >= deadline:
            break
        if beat:
            beat()
        time.sleep(2)
    if pending:
        raise RuntimeError("等待资料转换超时，请稍后重新提交生成")


def _load_materials(user_id: str, p: dict, temps: list) -> list:
    """正式资料+临时附件统一取正文（with_text）；不可用抛 RuntimeError（失败链丢临时附件）。"""
    mdicts = []
    for mid in list(p["material_ids"]) + temps:
        m = mats.get_material(mid, user_id, with_text=True)
        if not m or not (m.get("text_md") or "").strip():
            raise RuntimeError(f"资料 #{mid} 内容不可用，请检查后重试")
        mdicts.append(m)
    return mdicts


def _build_toc_pool(mdicts: list, user_id: str, beat=None) -> list:
    """路线 C 前置：逐资料懒提取全量清单（缓存复用，R5），全局编号 "资料id:条目号"。

    beat: 可选，beat(全局完成度 0~1)——把资料内分片进度折算成跨资料总比例
    （2026-11-18 用户裁定进度条按片爬坡；命中缓存的资料不推进，由 _Ramp
    按时间缓爬兑底）。"""
    pool = []
    nm = max(1, len(mdicts))
    for mi, m in enumerate(mdicts):
        def _piece(done, total, _mi=mi):
            if beat:
                beat((_mi + max(0.0, min(1.0, done / max(1, int(total))))) / nm)
        for i, it in enumerate(mats.ensure_toc(m, user_id, beat=_piece), 1):
            pool.append({"ref": f"{m['id']}:{i}", "item": it["item"], "title": m["title"]})
    return pool


def _audit_gaps(structure: dict, pool: list) -> list:
    """严格档逐节对账（§5.2）：清单中未被任何课文 toc_refs 覆盖的条目。"""
    covered = {r for mo in structure["modules"] for l in mo["lessons"]
               for r in (l.get("toc_refs") or [])}
    return [e for e in pool if e["ref"] not in covered]


def _run(task_id: str, user_id: str, p: dict) -> None:
    temps = list(p["temp_ids"])
    try:
        if temps or p["material_ids"]:
            _reg.update(task_id, stage="convert", pct=5)
        if temps:
            # 转换等待同样缓爬（5% 卡住同病灶，同一机制顺手治）
            with _Ramp(task_id, 5, 14):
                _wait_temp_ready(temps, user_id)
        mdicts = _load_materials(user_id, p, temps)
        # 自动路由（R1/R4 + 2026-11-17 R11：题目型强制配对 C 不看预算，普通资料预算内仍 A）。
        # 背景：A 路线课文阶段从不挂资料摘录，真题类素材必然盲写（事故 #1992 根因）；
        # 宁可错判成 C，不可漏判试卷（R11）；point/extend 走 C 时对账原本非强制（§8），
        # exam 时升为强制（R12）。
        total = sum(len(m["text_md"]) for m in mdicts)
        exam_flags = [mats.is_exam_material(m["title"], m["text_md"]) for m in mdicts]
        exam = any(exam_flags)
        route = "C" if mdicts and (exam or total > config.MATERIAL_INJECT_BUDGET) else "A"
        toc_pool: list = []
        if route == "C":
            _reg.update(task_id, stage="toc", pct=15)
            # 清单提取双心跳（2026-11-18 用户裁定）：按片跳位 + 定时缓爬，
            # 封顶 29 不越 generate 的 35；GLM 拥堵时进度条不再像死机
            with _Ramp(task_id, 15, 29) as ramp:
                toc_pool = _build_toc_pool(mdicts, user_id, beat=ramp.frac)
        _reg.update(task_id, stage="generate", pct=35 if route == "C" else 30)
        # R15 双喂：A 路线照旧全文；题目型且预算内（被强制转 C）→ 全文与编号清单一并
        # 喂结构生成，消除小卷切 C 后"只见条目名"的结构质量回归；超预算大卷仍只喂清单。
        material_text = ""
        if mdicts and (route == "A" or (exam and total <= config.MATERIAL_INJECT_BUDGET)):
            material_text = "\n\n".join(f"【{m['title']}】\n{m['text_md']}" for m in mdicts)
        kps = _kp_overview(user_id, p)
        structure = cs.generate_course_structure(
            p["goal_text"], p["subject_disp"], kps,
            material_text=material_text, focus_mode=p["focus_mode"],
            study_minutes=p["study_minutes"], course_kind=p.get("course_kind", ""),
            user_id=user_id,
            toc_pool=toc_pool or None)
        gaps: list = []
        if route == "C" and (p["focus_mode"] == "strict" or exam):
            # R12：题目型不分档位强制全覆盖对账；Major-3：对账范围只圈 exam 资料的
            # 清单条目（混合目标讲义缺口不连坐）；gap_pool 口径贯穿对账/续生成/落库。
            _reg.update(task_id, stage="audit", pct=70)
            if exam:
                exam_ids = {m["id"] for m, f in zip(mdicts, exam_flags) if f}
                gap_pool = [e for e in toc_pool
                            if str(e["ref"]).split(":")[0] in {str(i) for i in exam_ids}]
            else:
                gap_pool = toc_pool
            gaps = _audit_gaps(structure, gap_pool)
            rounds = 0
            # 熔断（Major-4 限档）：仅非 strict+exam 且缺口超两轮续生成理论承载上限时
            # 跳过自动续生成直接落 gaps；strict 完整维持 R8 两轮口径不变
            capped = (p["focus_mode"] != "strict" and exam and len(gaps) > AUDIT_CAP)
            if capped:
                log.log("course", "exam_audit_capped", "warn",
                        {"uid": user_id, "gaps": len(gaps), "cap": AUDIT_CAP})
            try:
                while gaps and rounds < AUDIT_ROUNDS and not capped:
                    rounds += 1
                    titles = ([mo["title"] for mo in structure["modules"]]
                              + [l["title"] for mo in structure["modules"] for l in mo["lessons"]])
                    # 续生成走现成 extend 机制（追加不覆盖）；ref_valid 锁定缺口编号，
                    # 新课文只能引用未覆盖条目 → 每轮对账严格递减，不会原地踏步；
                    # 单节课不变量（2026-11-24 裁定）：不新增模块，只往唯一模块
                    # 追加连讲课（评审修M2，否则落库后 course_kind=single 却是多模块）
                    if p.get("course_kind") == cs.KIND_SINGLE:
                        mo0 = structure["modules"][0]
                        ext = cs.generate_course_extension(
                            p["goal_text"], p["subject_disp"], titles, "add_lesson",
                            mo0["title"], user_id=user_id, gap_items=gaps,
                            ref_valid={g["ref"] for g in gaps})
                        mo0["lessons"] += ext["lessons"]
                    else:
                        ext = cs.generate_course_extension(
                            p["goal_text"], p["subject_disp"], titles, "add_module",
                            user_id=user_id, gap_items=gaps,
                            ref_valid={g["ref"] for g in gaps})
                        structure["modules"] += ext["modules"]
                    gaps = _audit_gaps(structure, gap_pool)
                # 2 轮后仍不满 → 照常生成 + 未覆盖清单入库明示（R8，一键补齐入口）
            except cr.InsufficientCreditsError:
                raise                        # 402 语义不变，绝不吞（R10 既有口径）
            except Exception as e:  # noqa: BLE001 Minor-10：provider 裸异常同样入降级面
                if p["focus_mode"] == "strict":
                    raise                    # strict 维持现口径（整任务失败不落脏）
                # point/extend+exam：续生成失败降级——structure 保留、gaps 照落、任务照常成功
                log.log_error("course", "exam_audit_degraded", e,
                              {"uid": user_id, "gaps": len(gaps)})
        _reg.update(task_id, stage="save", pct=85)
        result = _persist(user_id, p, structure, temps, gaps)
        # R2：临时附件随生成成功转正（永久保留，进个人知识库）
        for mid in temps:
            mats.promote(mid, user_id)
        _reg.finish(task_id, "done", user_id, stage="done", pct=100, **result)
        log.log_success("course", "goal_gen_task",
                        {"uid": user_id, "goal": result["goal"]["id"],
                         "materials": len(mdicts), "route": route, "exam": exam,
                         "focus": p["focus_mode"], "gaps": len(gaps)})
    except cr.InsufficientCreditsError as e:
        _cleanup_temps(temps, user_id)
        _reg.finish(task_id, "error", user_id, stage="failed", error=str(e),
                    credits_insufficient=True, credit_balance=e.balance)
        log.log_error("course", "goal_gen_credits", e, {"uid": user_id})
    except Exception as e:  # noqa: BLE001 任何失败都不落脏数据，临时附件一律丢弃
        _cleanup_temps(temps, user_id)
        msg = str(e)[:300] or type(e).__name__
        _reg.finish(task_id, "error", user_id, stage="failed", error=msg)
        log.log_error("course", "goal_gen_task", e, {"uid": user_id})


def _kp_overview(user_id, p) -> list:
    """已有知识点概览（提示词衔接）；个人学习不查（R7 不提取不入库，无衔接对象）。"""
    if p["subject"] == PERSONAL:
        return []
    with _db() as conn:
        return [r[0] for r in conn.execute(
            "SELECT point_name FROM knowledge_points WHERE user_id=? AND subject_name=? LIMIT 200",
            (str(user_id), p["subject"])).fetchall()]


def _persist(user_id: str, p: dict, structure: dict, temps: list, gaps: list) -> dict:
    """单事务落库：goals（含新列+对账未满清单）→ modules → lessons（含 toc_refs）→
    goal_materials；回读 goal+树。"""
    # 延迟导入：service 运行于后台线程，此刻 routes_courses 必已加载（任务由其受理）；
    # 复用其读回函数，禁止复制实现（公共函数注册制）
    from routes_courses import _goal_row, _tree_rows
    conn = _db()
    try:
        cur = conn.execute(
            "INSERT INTO learning_goals (user_id, subject_name, goal_text, status, "
            "study_minutes, course_kind, focus_mode, coverage_gap) VALUES (?,?,?,'ready',?,?,?,?)",
            (user_id, p["subject"], p["goal_text"], p["study_minutes"],
             p.get("course_kind", ""), p["focus_mode"],
             json.dumps(gaps, ensure_ascii=False)))
        goal_id = cur.lastrowid
        for mo, m in enumerate(structure["modules"], 1):
            cur = conn.execute(
                "INSERT INTO course_modules (goal_id, ord, title, description) VALUES (?,?,?,?)",
                (goal_id, mo, m["title"], m["description"]))
            mid = cur.lastrowid
            for lo, l in enumerate(m["lessons"], 1):
                conn.execute(
                    "INSERT INTO course_lessons (module_id, ord, title, description, "
                    "est_minutes, toc_refs) VALUES (?,?,?,?,?,?)",
                    (mid, lo, l["title"], l["description"], l["est_minutes"],
                     json.dumps(l.get("toc_refs") or [], ensure_ascii=False)))
        for mat_id in list(p["material_ids"]) + temps:
            conn.execute("INSERT INTO goal_materials (goal_id, material_id) VALUES (?,?)",
                         (goal_id, mat_id))
        conn.commit()
        goal = _goal_row(conn, goal_id, user_id)
        mods, progress = _tree_rows(conn, goal_id, user_id)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"goal": goal, "modules": mods, "progress": progress, "coverage_gap": gaps}


def _cleanup_temps(temps: list, user_id: str) -> None:
    """失败路径：conv_temp 附件删除（行+文件），正式资料不动。"""
    for mid in temps:
        try:
            mats.discard(mid, user_id)
        except Exception as e:  # noqa: BLE001 清理失败只记日志，不掩盖主错误
            log.log_error("course", "goal_gen_temp_cleanup", e, {"mid": mid})
