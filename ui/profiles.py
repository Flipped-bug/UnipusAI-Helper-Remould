# -*- coding: utf-8 -*-
"""配置组（profile）的存取：一个组 = 一份完整 config.json。

四条硬约束：
1. **老用户零迁移**：项目根的 `config.json` 就是第一组（`g1`），不改名、不搬家，
   现有 `Config.from_json(config.json)` 与设置页写盘行为完全不变。
2. **新组另存**：新建组写到 `configs/<gid>.json`，每个文件都是一份格式与
   `ui/config_store.save_config` 逐字节等价的完整配置，任何一组的路径都能直接喂给
   `UnipusAI_Helper.UCampusBot(config_path=...)`。
3. **索引只有一处**：`configs/profiles.json` 记组名、文件位置和「上次用哪组」，
   它是唯一的真相；组文件本身不带名字。
4. **纯 Python**：本模块不 import PyQt，可以离线测（`tests/_verify_profiles.py`）。

组 id 用 `g1` / `g2` / …（不用中文名当文件名，避免路径编码问题）；组名只是显示用，
允许重名，靠 id 区分。
"""
import contextlib
import json
import os
import re
import sys
import time

from ui import config_store

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    # 本文件在 <root>/ui/profiles.py，往上两级是项目根
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

GROUPS_DIR_NAME = "configs"
INDEX_NAME = "profiles.json"
DEFAULT_GROUP_ID = "g1"
DEFAULT_GROUP_NAME = "默认配置"
MAX_NAME_LEN = 24


def groups_dir() -> str:
    return os.path.join(BASE_DIR, GROUPS_DIR_NAME)


def index_path() -> str:
    return os.path.join(groups_dir(), INDEX_NAME)


# ---------------------------------------------------------------- 名字
_NAME_BAD = re.compile(r"[\\/:*?\"<>|\r\n\t]")


def clean_name(name: str, fallback: str = "") -> str:
    """把用户输入的组名收干净：去首尾空白、去路径非法字符、限长。"""
    text = _NAME_BAD.sub(" ", str(name or "")).strip()
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = fallback or "未命名配置"
    return text[:MAX_NAME_LEN]


def suggest_name(existing_names=(), base: str = "配置组") -> str:
    """起一个不重名的默认组名：配置组 2 / 配置组 3 …"""
    used = {str(x) for x in (existing_names or ())}
    if base not in used:
        return base
    for i in range(2, 1000):
        candidate = "%s %d" % (base, i)
        if candidate not in used:
            return candidate
    return base


# ---------------------------------------------------------------- 索引
def _blank_index() -> dict:
    return {"version": 1,
            "groups": [{"id": DEFAULT_GROUP_ID, "name": DEFAULT_GROUP_NAME,
                        "file": config_store.CONFIG_NAME}],
            "last": DEFAULT_GROUP_ID}


def _normalize_entry(entry) -> dict:
    """把索引里的一条收敛成 {id, name, file}；不合法返回空 dict（由调用方丢掉）。"""
    if not isinstance(entry, dict):
        return {}
    gid = str(entry.get("id") or "").strip()
    if not re.fullmatch(r"g[0-9]{1,4}", gid):
        return {}
    file = str(entry.get("file") or "").strip()
    if not file:
        file = config_store.CONFIG_NAME if gid == DEFAULT_GROUP_ID else os.path.join(
            GROUPS_DIR_NAME, gid + ".json")
    return {"id": gid, "name": clean_name(entry.get("name"), gid), "file": file}


def load_index() -> dict:
    """读 `configs/profiles.json`；缺失/损坏/条目非法都安全回落。"""
    index = _blank_index()
    path = index_path()
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
        except Exception:
            raw = None
        if isinstance(raw, dict):
            entries = []
            for item in raw.get("groups") or ():
                entry = _normalize_entry(item)
                if entry:
                    entries.append(entry)
            if entries:
                index["groups"] = entries
            last = str(raw.get("last") or "").strip()
            if any(e["id"] == last for e in index["groups"]):
                index["last"] = last
    # 第一组永远在：老用户的 config.json 不能因为索引丢了就「消失」
    if not any(e["id"] == DEFAULT_GROUP_ID for e in index["groups"]):
        index["groups"].insert(0, {"id": DEFAULT_GROUP_ID, "name": DEFAULT_GROUP_NAME,
                                   "file": config_store.CONFIG_NAME})
    if not any(e["id"] == index.get("last") for e in index["groups"]):
        index["last"] = index["groups"][0]["id"]
    return index


def save_index(index: dict) -> bool:
    """写索引；顺手把 configs 目录建出来。失败返回 False（不抛）。"""
    try:
        os.makedirs(groups_dir(), exist_ok=True)
        payload = {"version": 1,
                   "groups": [dict(e) for e in (index or {}).get("groups") or ()],
                   "last": str((index or {}).get("last") or DEFAULT_GROUP_ID)}
        with open(index_path(), "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 并发
# 多开时（m01393 第 3 条）两个进程会同时改 profiles.json。读-改-写必须串起来，
# 否则「A 新建一组 + B 新建一组」会互相覆盖，最后只剩一组。用系统级文件锁：
# Windows 走 msvcrt.locking，其它平台走 fcntl.flock，拿不到就等一会儿再试。
INDEX_LOCK_TIMEOUT = 3.0


@contextlib.contextmanager
def index_lock(timeout: float = INDEX_LOCK_TIMEOUT):
    """给「读索引 → 改 → 写索引」这一段上锁；拿不到锁也放行（yield False）。"""
    try:
        os.makedirs(groups_dir(), exist_ok=True)
        handle = open(index_path() + ".lock", "a+b")
    except Exception:
        yield False
        return
    got = False
    deadline = time.time() + max(0.2, timeout)
    while time.time() < deadline:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            got = True
            break
        except Exception:
            time.sleep(0.05)
    try:
        yield got
    finally:
        if got:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
        try:
            handle.close()
        except Exception:
            pass


def mutate_index(mutator):
    """在锁里读索引 → 交给 mutator 改 → 写回。返回 mutator 的返回值。

    拿不到锁时 mutator 照样跑（单机单开的情况下锁永远拿得到；真拿不到时
    宁可冒一次覆盖风险，也不要让「新建配置组」直接失败）。
    """
    with index_lock():
        index = load_index()
        result = mutator(index)
        save_index(index)
        return result


# ---------------------------------------------------------------- 组
def list_groups() -> list:
    """所有组：[{id, name, file, path, exists, is_default}]，顺序按索引。"""
    index = load_index()
    out = []
    for entry in index["groups"]:
        path = resolve_file(entry["file"])
        out.append({"id": entry["id"],
                    "name": entry["name"],
                    "file": entry["file"],
                    "path": path,
                    "exists": os.path.exists(path),
                    "is_default": entry["id"] == DEFAULT_GROUP_ID})
    return out


def resolve_file(file: str) -> str:
    """索引里的相对文件名 → 绝对路径（已经是绝对路径就原样返回）。"""
    file = str(file or "").strip()
    if not file:
        return config_store.config_path()
    if os.path.isabs(file):
        return file
    return os.path.join(BASE_DIR, file)


def get_group(gid: str):
    """按 id 取一组信息；找不到返回 None。"""
    gid = str(gid or "").strip()
    for group in list_groups():
        if group["id"] == gid:
            return group
    return None


def find_group(keyword: str):
    """按 id 或组名找一组（命令行 `--profile` 两种写法都认）；找不到返回 None。"""
    keyword = str(keyword or "").strip()
    if not keyword:
        return None
    groups = list_groups()
    for group in groups:
        if group["id"] == keyword:
            return group
    exact = [g for g in groups if g["name"] == keyword]
    if exact:
        return exact[0]
    lowered = keyword.casefold()
    for group in groups:
        if group["name"].casefold() == lowered:
            return group
    return None


def group_path(gid: str, default: str = "") -> str:
    """组 id → 配置文件绝对路径；未知 id 返回 default（空则用根 config.json）。"""
    group = get_group(gid)
    if group:
        return group["path"]
    return default or config_store.config_path()


def load_group_config(gid: str) -> dict:
    """读某一组的配置（不存在就用默认值，与 config_store.load_config 行为一致）。"""
    return config_store.load_config(group_path(gid))


def save_group_config(gid: str, data: dict) -> str:
    """写某一组的配置，返回实际写入路径。第一组写的就是根 config.json。"""
    group = get_group(gid)
    if group is None:
        raise KeyError("配置组不存在: %s" % gid)
    target = group["path"]
    if not group["is_default"]:
        os.makedirs(os.path.dirname(target), exist_ok=True)
    return config_store.save_config(data, target)


def _next_id(groups) -> str:
    top = 0
    for group in groups:
        m = re.fullmatch(r"g([0-9]{1,4})", group.get("id") or "")
        if m:
            top = max(top, int(m.group(1)))
    return "g%d" % (top + 1)


def create_group(name: str = "", data: dict = None, from_gid: str = "") -> str:
    """新建一组，返回新组 id。

    data 给定时按它初始化；否则从 from_gid 复制；都没有就拿默认值。
    整个「取 id → 写组文件 → 记进索引」都在锁里做：多开时两个进程同时新建，
    不串起来会拿到同一个 gid、互相覆盖组文件。
    """
    if data is None:
        if from_gid:
            data = load_group_config(from_gid)
        else:
            data = dict(config_store.DEFAULT_CONFIG)
    payload = config_store.normalize(data=data)
    holder = {}

    def _mutate(index):
        gid = _next_id(index["groups"])
        label = clean_name(name, suggest_name([g["name"] for g in index["groups"]]))
        entry = {"id": gid, "name": label,
                 "file": os.path.join(GROUPS_DIR_NAME, gid + ".json")}
        target = resolve_file(entry["file"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        config_store.save_config(payload, target)
        index["groups"].append(entry)
        holder["gid"] = gid
        return gid

    mutate_index(_mutate)
    return holder.get("gid") or DEFAULT_GROUP_ID


def rename_group(gid: str, name: str) -> bool:
    """改组名（只改显示名，id 与文件位置不动）。"""
    gid = str(gid or "").strip()

    def _mutate(index):
        for entry in index["groups"]:
            if entry["id"] == gid:
                entry["name"] = clean_name(name, entry["name"])
                return True
        return False

    return bool(mutate_index(_mutate))


def delete_group(gid: str) -> bool:
    """删一组：第一组不许删；删掉组文件，索引里同步去掉。"""
    gid = str(gid or "").strip()
    if not gid or gid == DEFAULT_GROUP_ID:
        return False
    removed_holder = {}

    def _mutate(index):
        keep, removed = [], None
        for entry in index["groups"]:
            if entry["id"] == gid:
                removed = entry
            else:
                keep.append(entry)
        if removed is None:
            return False
        index["groups"] = keep
        if index.get("last") == gid:
            index["last"] = keep[0]["id"]
        removed_holder["entry"] = removed
        return True

    if not mutate_index(_mutate):
        return False
    try:
        target = resolve_file(removed_holder["entry"]["file"])
        if os.path.exists(target) and removed_holder["entry"]["file"] != config_store.CONFIG_NAME:
            os.remove(target)
    except Exception:
        pass
    return True


def can_delete(gid: str) -> bool:
    """只有第一组以外的组能删。"""
    gid = str(gid or "").strip()
    return bool(gid) and gid != DEFAULT_GROUP_ID and get_group(gid) is not None


# ---------------------------------------------------------------- 上次用哪组
def last_group_id() -> str:
    """上次启动用的组；索引丢了就回第一组。"""
    return load_index().get("last") or DEFAULT_GROUP_ID


def set_last_group(gid: str) -> bool:
    gid = str(gid or "").strip()

    def _mutate(index):
        if not any(e["id"] == gid for e in index["groups"]):
            return False
        index["last"] = gid
        return True

    return bool(mutate_index(_mutate))


def ensure_layout() -> bool:
    """启动时调一次：把索引补全（老用户没有 profiles.json 也不报错）。"""
    return save_index(load_index())
