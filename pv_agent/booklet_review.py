"""Review drawing-backed batches without copying relation identifiers through the model."""

from __future__ import annotations

import asyncio
from collections import defaultdict
import json
from math import ceil

from langchain_core.messages import HumanMessage

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.confirmations import (
    CONNECTION_ORDER_FIELD, RELATION_FIELDS, required_relation_decisions, series_path_proof,
)
from pv_topology.contracts.evidence import EVIDENCE_FOR_STATUS

from . import confirmations, coverage
from .review_json import parse_review
from .model_errors import classify_model_error, is_retryable_model_error


def _tiles(bounds):
    x, y, r, b = bounds
    cols, rows = ceil((r-x)/1700), ceil((b-y)/1250)
    w, h = (r-x)/cols, (b-y)/rows
    for i in range(rows):
        for j in range(cols):
            yield [x+j*w, y+i*h, x+(j+1)*w, y+(i+1)*h]


def _pack(topology):
    """Keep model-visible coordinates in the same display frame as the original PDF."""
    pages = defaultdict(list)
    devices = {item["uid"]: item["original_code"] for group in topology["devices"].values() for item in group}
    sheets = {d["inverter_id"]: d["source_refs"][0]["unit_id"] for d in topology["system_inverters"]}
    links = {r["string_uid"]: r for r in topology["relations"]["string_connections"]}
    series = {r["string_uid"]: r for r in topology["relations"]["series"]}
    parents = {r["source_uid"]: devices.get(r["target"]["target_uid"])
               for r in topology["relations"]["mppt_inverters"]}
    for string in topology["strings"]:
        sid = string["string_uid"]
        link = links[sid]
        ref = string["source_ref"]
        points = []
        proof = series_path_proof(series[sid])
        for mid in (() if proof else string["ordered_module_ids"] or string.get("member_ids") or []):
            x, y, r, b = topology["modules"][mid]["source_ref"]["bbox"]
            points.append([round((x+r)/2), round((y+b)/2)])
        fields = [(series[sid], key) for key in RELATION_FIELDS["series"]]
        connections = RELATION_FIELDS["string_connections"]
        fields.extend((link, k) for k in connections)
        if link.get(CONNECTION_ORDER_FIELD) is not None:
            fields.append((link, CONNECTION_ORDER_FIELD))
        values = [devices.get(link[k]["target_uid"]) for k in connections]
        facts = [string["string_id"], [round(v) for v in ref["bbox"]], *values,
                 (link.get(CONNECTION_ORDER_FIELD) or {}).get("value"), len(series[sid]["module_uids"]) if proof else points]
        if not values[1] and link["mppt"].get("candidates"):
            facts.append(sorted([[parents.get(k), devices[k]] for k in link["mppt"]["candidates"]],
                                key=lambda pair: (pair[0] or "", pair[1])))
        pages[ref["unit_id"]].append((facts, fields))
    source = topology.get("source") or {}
    tracks = {(i["inverter_id"], i["mppt"]): i["source_ref"]["unit_id"]
              for i in source.get("mppt_inventory", [])}
    for row in topology["relations"]["mppt_inverters"]:
        parent = parents[row["source_uid"]]
        code = devices[row["source_uid"]]
        pages[tracks.get((parent, code), sheets.get(parent))].append(([code, parent], [(row, "target")]))
    for row in topology["relations"].get("terminal_mppts", []):
        target = row["target"]["target_uid"]
        inverter, mppt = parents.get(target), devices.get(target)
        page = tracks.get((inverter, mppt), sheets.get(inverter))
        pages[page].append(([devices[row["source_uid"]], mppt, inverter], [(row, "target")]))
    return pages


def _reading(facts):
    if len(facts) <= 3:
        return facts
    return [facts[0].partition("@")[0], *facts[2:7]]


def _verified_readings(answer, batch_id, rows):
    if set(answer) != {"batch_id", "decisions"} or answer["batch_id"] != batch_id:
        return False
    decisions = answer["decisions"]
    if not isinstance(decisions, list) or len(decisions) != len(rows):
        return False
    for index, (item, row) in enumerate(zip(decisions, rows, strict=True), 1):
        if (not isinstance(item, dict) or set(item) != {"row", "decision", "observed"}
                or type(item["row"]) is not int or item["row"] != index or item["decision"] != "verified"
                or json.dumps(item["observed"]) != json.dumps(_reading(row))):
            return False
    return True


def _decisions(records):
    for facts, fields in records:
        reason = "原图逐行核对 " + json.dumps(_reading(facts), ensure_ascii=False)
        for row, field in fields:
            item = row[field]
            status = item["status"]
            if status == "confirmed" and item.get("method") == "reasoned":
                status = "inferred"
            basis = reason
            if field in ("membership", "order") and series_path_proof(row):
                basis = "程序逐边核对同一原图连续线路及完整成员集合。原图语义核查：" + reason
            yield dict(target_object=row["uid"], field=field, status=status,
                       evidence_class=EVIDENCE_FOR_STATUS[status], reason=basis)


def _issue_groups(issues):
    groups = defaultdict(list)
    for i in issues:
        if i["status"] == "open":
            ref = i.get("source_ref") or {}
            groups[ref.get("unit_id"), i["type"]].append(i)
    return groups


def _occupied_ports(rows):
    """Count printed string cells independently of their disputed equipment names."""
    ports = []
    for row in rows:
        if row["usage_status"] == "unused":
            continue
        marker = row.get("usage_marker")
        if not marker or marker == "blank" or not row.get("usage_source_ref"):
            return None
        ports.append(row["terminal"])
    return ports


def _note_bounds(systems, uid):
    boxes = []
    for device in systems:
        if device["source_refs"][0]["unit_id"] != uid or not device.get("tracks"):
            continue
        boxes.append(device["source_refs"][1]["bbox"])
        boxes.extend(track["source_ref"]["bbox"] for track in device["tracks"])
    if boxes:
        left, top, right, bottom = zip(*boxes)
        return [max(0, min(left)-6), max(0, min(top)-4), max(right)+6, max(bottom)+4]
    return None


def _read_json(text):
    try:
        value = parse_review(text)
    except ValueError:
        return {}
    if isinstance(value, list) and all(isinstance(item, dict) and len(item) == 1 for item in value):
        merged = {k: v for item in value for k, v in item.items()}
        if len(merged) == len(value):
            return merged
    return value if isinstance(value, dict) else {}


def _survey_basis(answer, covered=(), references=()):
    missed = answer.get("missed_wiring")
    if not isinstance(missed, list) or any(
            not isinstance(page, (str, int)) or str(page).removeprefix("P") not in covered for page in missed):
        return None
    basis = answer.get("basis")
    if isinstance(basis, list):
        entries = {}
        for item in basis:
            if not isinstance(item, dict) or set(item) != {"page", "purpose"}:
                return None
            key = item["page"]
            if not isinstance(key, str) or key in entries:
                return None
            entries[key] = item["purpose"]
        basis = entries
    if references and (not isinstance(basis, dict) or basis.keys() != set(references)):
        return None
    if isinstance(basis, dict) and basis and all(isinstance(v, str) and v.strip() for v in basis.values()):
        return json.dumps(basis, ensure_ascii=False)
    if isinstance(basis, str) and basis.strip():
        return basis
    return None


async def _read_group(requests):
    # Finish all in-flight work before returning control to the agent.
    results = await asyncio.gather(*requests, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


class BookletReview:
    def __init__(self, gateway, model, callbacks, budget):
        self.gateway = gateway
        self.model = model
        self.callbacks = callbacks
        self.budget = budget
        self.views = defaultdict(list)
        self.refs = defaultdict(list)
        self.finding = None
        self.latest = None
        self.partial_access = False
        self.reviewed_selection = None
        self.retryable_review_failure = False
        self.review_lock = asyncio.Lock()
        self.retained = None
        self.issue_findings = []
        self.string_refs = {}
        self.issue_observations = defaultdict(set)
        self.labels = {}
        self.locators = {}
        self.crops = {}
        self.bounds = {}

    async def tool(self, name, args):
        self.budget.reserve_tool_call("lead")
        result = await self.gateway.invoke("lead", name, args, self.gateway.units, automatic=name == "extract")
        self.budget.after_tool_call("lead", name, result)
        return result

    async def ask(self, prompt, units, crops=None, *, can_split=False):
        blocks = [{"type": "text", "text": prompt}]
        if crops:
            blocks.extend(crops)
        else:
            for uid in units:
                blocks.extend(self.views[uid])
        retries = 0
        while True:
            self.budget.begin_model_call("lead")
            try:
                message = await self.model.ainvoke([HumanMessage(content=blocks)], config={"callbacks": self.callbacks})
                break
            except Exception as exc:
                failure = classify_model_error(exc)
                if (not failure or not failure.retryable or retries >= self.gateway.settings.model_retries
                        or can_split and failure.status_code in (502, 504)):
                    raise
                retries += 1
                await asyncio.sleep(min(2 ** (retries - 1), 10))
        answer = _read_json(message.text)
        self.gateway.record("lead", "review_originals", unit_ids=units, observation=message.text[:2500])
        return answer

    async def originals(self, units):
        for unit in units:
            uid = unit["unit_id"]
            for bbox in _tiles(unit["signals"]["bounds"]):
                reply = await self.crop(uid, bbox, 1)
                if not reply:
                    return False
                self.views[uid].extend(reply)
                self.refs[uid].extend(json.loads(b["text"])["source_ref"] for b in reply if b["type"] == "text")
        return True

    async def resolve_parent(self, groups):
        changes: list[dict] = []
        for (uid, kind), issues in groups.items():
            if kind != "cross_page_review":
                continue
            for issue in issues:
                if issue.get("reason") != "system_label_counts" or not issue.get("inverter_id"):
                    continue
                targets = [i for i in groups.get((uid, "missing_inverter"), ())
                           if i["string_id"] in issue["string_ids"]]
                if not targets:
                    continue
                ref = issue["source_ref"]
                view = await self.tool("view_unit", dict(unit_id=uid, bbox=ref["bbox"], scale=3))
                if not isinstance(view, list):
                    return False
                answer = await self.ask(
                    "查看本页分区、接线说明和最后的重号局部。只判断局部的全部线路是否有唯一共同逆变器。"
                    "保留重复串号及MPPT未决。仅返回JSON，inverter_id填图上的完整INV编号或null，"
                    "basis写明分区及原图依据。", [uid], self.views[uid] + view)
                if (answer.get("inverter_id") != issue["inverter_id"]
                        or not isinstance(answer.get("basis"), str) or not answer["basis"].strip()):
                    continue
                source_ref = json.loads(view[0]["text"])["source_ref"]
                self.refs[uid].append(source_ref)
                changes.extend(dict(type="electrical", region_id=i["region_id"], route_id=i["route_id"],
                                    inverter_id=issue["inverter_id"], source_ref=source_ref, basis=answer["basis"])
                               for i in targets)
        if changes:
            result = await self.tool("extract", {"config": {"corrections": changes}})
            self.latest = result
            if "error" in result:
                return False
        return True

    def issue_failure(self, uid, questions, answer):
        self.finding = dict(unit_id=uid, questions=questions, answer=answer)
        self.issue_findings.append(self.finding)

    def issue_sources(self, item):
        yield item.get("source_ref")
        yield from item.get("source_refs", [])
        for name in [item.get("string_id"), *item.get("string_ids", [])]:
            if name in self.string_refs:
                yield self.string_refs[name]

    async def review_issues(self, uid, groups):
        questions: dict[str, dict] = {}
        units = [uid]
        for (page, kind), items in groups.items():
            if page != uid:
                continue
            areas: dict[str, list] = defaultdict(list)
            for item in items:
                for ref in self.issue_sources(item):
                    if not ref or not ref.get("bbox"):
                        continue
                    source = ref.get("unit_id", uid)
                    if source not in units:
                        if not self.views[source] or not self.refs[source]:
                            self.issue_failure(uid, questions, {"missing_original": source})
                            return None
                        units.append(source)
                    if ref["bbox"] not in areas[source]:
                        areas[source].append(ref["bbox"])
            questions[f"Q{len(questions)+1}"] = dict(
                type=kind, descriptions=sorted({i["description"] for i in items}), boxes=areas)
        if len(questions) == 1 and questions["Q1"]["type"] == "registration_unresolved":
            answer = await self.ask(
                '检查本页原图是否提供能将屋面定位到全站坐标系的唯一控制点或跨页配准坐标。'
                '仅回答JSON对象，can_register填true或false，basis简述本页实际图名和定位证据或缺口。'
                '仅有局部间距、方位或示意符号不足以确定全站位置。', [uid])
            reason = answer.get("basis")
            if (set(answer) != {"can_register", "basis"} or answer["can_register"] is not False
                    or not isinstance(reason, str) or not reason.strip()):
                self.issue_failure(uid, questions, answer)
                return None
            return [dict(type="unresolved", issue_id=i["issue_id"], reason=reason, checked_refs=self.refs[uid])
                    for i in groups[uid, "registration_unresolved"]]
        prompt = (
            '只回答下列原图坐标框中的问题，不要另行统计容量。cable axis指没穿过任何组件内部的线，'
            '请核实该线能否唯一归入某串。同类重复问题合并判断。不同屋面若无唯一共同控制点，'
            '则跨页配准仍未决。重号线路若可互换则归属仍未决。missing_mppt指唯一物理设备，'
            '同号但分属不同逆变器的MPPT仍是未决。能唯一纠正的问题在fix说明。'
            '只有能指出具体电气关系变更时才填fix。图签、图例线没有可修正的电气连接，需在defer中说明原图位置与依据。'
            '仅返回JSON对象，fix为需纠正项数组，每项含question问题编号和basis原图依据，defer为未决问题编号到原图依据的字典。'
            f'逐项回答{list(questions)}，每个未决问题以原编号为键，值为简短文字。'
            '若没有足够依据做纠正，仍需逐项返回未决理由，不能省略。'
            + json.dumps(questions, ensure_ascii=False))
        answer = await self.ask(prompt, units)
        if len(questions) == 1 and answer.keys() == questions.keys():
            answer = await self.ask(
                '上次仅返回了问题编号，未明确处置。请重新查看原图，顶层必须同时返回 fix 数组与 defer 对象。'
                + prompt, units)
        defer = answer.get("defer")
        if (set(answer) != {"fix", "defer"} or answer.get("fix") != [] or not isinstance(defer, dict)
                or defer.keys() != questions.keys()
                or not all(isinstance(v, str) and v.strip() for v in defer.values())):
            if len(questions) > 1:
                corrections = []
                for question in questions.values():
                    key = uid, question["type"]
                    result = await self.review_issues(uid, {key: groups[key]})
                    if result is not None:
                        corrections.extend(result)
                return corrections
            self.issue_failure(uid, questions, answer)
            return None
        corrections = []
        for q, question in questions.items():
            for issue in groups[uid, question["type"]]:
                related = {uid, *(ref["unit_id"] for ref in self.issue_sources(issue) if ref and "unit_id" in ref)}
                refs = [ref for source in units if source in related for ref in self.refs[source]]
                corrections.append(dict(type="unresolved", issue_id=issue["issue_id"], reason=defer[q], checked_refs=refs))
        return corrections

    async def local_views(self, uid, records, systems, originals):
        boxes = defaultdict(list)
        for _, fields in records:
            for row, field in fields:
                for ref in self.locators.get((row.get("uid"), field), ()):
                    boxes[ref["unit_id"]].append(ref["bbox"])
        if not boxes:
            related = {d["diagram_rows"][0]["source_ref"]["unit_id"] for d in systems
                       if d.get("diagram_rows") and d["source_refs"][0]["unit_id"] == uid}
            return [uid, *sorted(related - {uid})], self.views[uid] + originals.get(uid, [])
        blocks = []
        for page, areas in boxes.items():
            x, y, r, b = zip(*areas)
            left, top, right, bottom = self.bounds[page]
            bbox = (max(left, min(x)-28), max(top, min(y)-28), min(right, max(r)+28), min(bottom, max(b)+28))
            for tile in _tiles(bbox):
                scale = min(3, 1750/(tile[2]-tile[0]), 1450/(tile[3]-tile[1]))
                if not (reply := await self.crop(page, tile, scale)):
                    return [], []
                blocks.extend(reply)
        names = {_parent(entry) for entry in records}
        selected = [d for d in systems if d["inverter_id"] in names or None in names]
        note = _note_bounds(selected, uid)
        if note:
            if not (reply := await self.crop(uid, note, 3)):
                return [], []
            blocks.extend(reply)
        return list(dict.fromkeys([uid, *boxes])), blocks

    async def crop(self, uid, bbox, scale):
        key = uid, tuple(bbox), scale
        if key not in self.crops:
            reply = await self.tool("view_unit", dict(unit_id=uid, bbox=bbox, scale=scale))
            if not isinstance(reply, list) or not any(v["type"] == "image_url" for v in reply):
                return None
            meta = json.loads(reply[0]["text"])
            if meta["scale"] < 1:
                # The renderer reduced the scale to fit its image budget. Reopen
                # both halves in detail, never cite the rejected overview.
                x, y, r, b = bbox
                if max(r-x, b-y) <= 256:
                    return None
                if r-x >= b-y:
                    parts = ([x, y, (x+r)/2, b], [(x+r)/2, y, r, b])
                else:
                    parts = ([x, y, r, (y+b)/2], [x, (y+b)/2, r, b])
                reply = []
                for part in parts:
                    if not (detail := await self.crop(uid, part, scale)):
                        return None
                    reply.extend(detail)
            self.crops[key] = reply
        return self.crops[key]

    async def review_batch(self, uid, records, systems, originals, dispute=None, split=None, refs=None):
        units, blocks = await self.local_views(uid, records, systems, originals)
        if not units:
            return None
        batch = dict(unit=uid, rows=[facts for facts, _ in records])
        token = fingerprint(batch)[:12]
        if records[0][1][0][1] == "target" and len(records[0][0]) == 3:
            task = "核对物理端子清单，每行是[端子,MPPT,逆变器]。包括未接线端子，只核实设备层级。"
        elif records[0][1][0][1] == "target":
            task = (
                '本批只核对逆变器的物理MPPT清单。每行是[设备内部的MPPT编号,所属逆变器]。'
                '请根据接线说明及系统图判断每台逆变器是否具有所列MPPT。不同设备允许有同号MPPT。'
                '本批不包含屋面组串到设备的映射。')
        else:
            task = (
                '本批只验收部分屋面组串。每行依次为串标识、标注框、逆变器、MPPT、端子、'
                '接入次序、组件数或沿线组件中心序列。@后为内部路径标识。接入次序按系统图自上而下，'
                '允许与印刷号不同。null是未决，端子无编号或上级不唯一时应保留未决。'
                '第七列为数字时程序已由同一条原图走线逐边验证全部成员与顺序，只需检查串标识、归属、'
                '接线顺序和未决项的原图语义。第七列为坐标数组时还须核实成员与顺序。'
                '只核对本批标注框内的路径，用位置、完整印刷标注及括号内的组件数区分同号串。'
                '对null核实保留未决是否合理。若原图确实无法唯一归属且其余字段正确，应明确接受该未决状态。'
                '若可从原图唯一确定却填null，或其他字段有误，则拒绝并指出具体路径与依据。')
            if any(len(row) == 8 for row, _ in records):
                task += ('第八列为候选物理设备列表，每项是[逆变器,MPPT]。第四列核验唯一物理设备，'
                         '不同逆变器上的同号MPPT是不同设备。若只能确定局部编号，第四列必须为null。'
                         '请核对候选组合及原图是否能排除其中任一项。')
            labels = {row[0]: self.labels[uid, row[0]] for row, _ in records if (uid, row[0]) in self.labels}
            if labels:
                task += "待核对的印刷标注" + json.dumps(labels, ensure_ascii=False)
            findings = {row[0]: sorted(self.issue_observations[uid, row[0]]) for row, _ in records
                        if (uid, row[0]) in self.issue_observations}
            if findings:
                task += "对应路径已有调查依据" + json.dumps(findings, ensure_ascii=False)
            parents = {_parent(entry) for entry in records}
            readings = {d["inverter_id"]: [r["code"] for r in d["diagram_rows"]]
                        for d in systems if d.get("diagram_rows") and d["inverter_id"] in parents}
            if readings:
                task += "系统图原图已独立转录，按接入次序为" + json.dumps(readings, ensure_ascii=False)
        if dispute and len(records) == 1 and records[0][1][0][1] != "target":
            x, y, r, b = records[0][0][1]
            left, top, right, bottom = self.bounds[uid]
            area = [max(x - 2, left), max(y - 2, top), min(r + 2, right), min(b + 2, bottom)]
            if not (detail := await self.crop(uid, area, 8)):
                return None
            blocks = [*blocks, *detail]
            task += "最后一张局部原图只放大当前串标注框，接线关系仍需结合前面的原图核对。"
        if dispute:
            task += ('请逐条核对以下异议。按逆变器名称定位接线说明放大图，逐字读取对应的MPPT与组串，'
                     '并与系统图核对。异议涉及本子集且无法用原图排除则拒绝。' + dispute)
        columns = ('与清单每行同样格式的原图读数' if records[0][1][0][1] == "target" else
                   '[串标识去掉@及其后缀,逆变器,MPPT,端子,接入次序,组件数或组件中心序列]，最后一项沿用第七列格式，坐标数组必须逐个按顺序返回')
        prompt = (task + f'仅输出JSON对象，batch_id填 {token}，decisions为对应每行的数组。'
                  '按原顺序从1连续编号，不合并不漏行。核实后每行只填{"row":行号,"decision":"verified","observed":原图读数}。'
                  f'原图读数为{columns}，设备编号沿用输入格式。已证实无法唯一确定的字段读数填null。'
                  '若发现冲突或证据不足，改填{"row":行号,"decision":"conflict"或"insufficient","reason":"具体依据"}。'
                  + json.dumps(batch, ensure_ascii=False, separators=(",", ":")))
        can_split = len(records) > 1
        gateway_failure = False
        try:
            answer = await self.ask(prompt, units, blocks, can_split=can_split)
        except Exception as exc:
            failure = classify_model_error(exc)
            if not failure or not failure.retryable:
                raise
            self.retryable_review_failure = True
            gateway_failure = can_split and failure.status_code in (502, 504)
            if not gateway_failure and len(records) <= 6:
                raise
            answer = {}
        if _verified_readings(answer, token, batch["rows"]):
            if refs is not None:
                refs.extend(json.loads(b["text"])["source_ref"] for b in blocks if b["type"] == "text")
            return units, "逐行核对 " + json.dumps([_reading(row) for row in batch["rows"]], ensure_ascii=False)
        decisions = answer.get("decisions")
        reason = " ".join(str(item["reason"]) for item in decisions
                          if isinstance(item, dict) and item.get("reason")) if isinstance(decisions, list) else ""
        if gateway_failure or len(records) > 6 or (split and len(records) > 1 and answer.get("batch_id") == token):
            middle = len(records) // 2
            if split:
                return await split(records[:middle], records[middle:], str(reason or dispute or ""))
            explanations = []
            for part in (records[:middle], records[middle:]):
                checked = await self.review_batch(uid, part, systems, originals, str(reason or dispute or ""))
                if checked is None:
                    return None
                explanations.append(checked[1])
            return units, "\n".join(explanations)
        self.finding = dict(unit_id=uid, batch_id=token, answer=answer)
        return None

    async def transcribe(self, unit, group):
        prompt = ('直接转录每个原图块的逆变器INV编号和最左侧沿接线自上而下的组串编号。'
                  '保持原顺序，不排序，忽略组件序号。仅输出JSON，形如 {"INV编号":["S01","S02"]}。')
        crops = [block for _, _, crop in group for block in crop]
        answer = await self.ask(prompt, [unit], crops)
        expected = {code: labels for code, labels, _ in group}
        if answer != expected:
            if len(group) == 1:
                self.finding = dict(unit_id=unit, expected=expected, answer=answer)
                return None
            for entry in group:
                if await self.transcribe(unit, [entry]) is None:
                    return None
        return {code: len(labels) for code, labels in expected.items()}

    async def finish_pending(self):
        """Run the remaining evidence-bound batches as soon as a corrected draft is submitted."""
        g = self.gateway
        async with self.review_lock:
            if (not self.partial_access or g.delivery is not None or not g.receipt.is_file()
                    or not confirmations.record_path(g.store, g.task).is_file()):
                return None
            receipt = json.loads(g.receipt.read_bytes())
            digest = coverage.selection_digest(g.store, g.task)
            if not digest or receipt.get("string_count_digest") != digest:
                return None
            if g.store.read_artifact(g.task, "result")["open_issues"]:
                return None
            confirmation_document = json.loads(
                confirmations.record_path(g.store, g.task).read_bytes()
            )
            selected = fingerprint([
                receipt,
                g.store.read_artifact(g.task, "topology"),
                confirmation_document,
            ])
            if selected == self.reviewed_selection:
                return None
            self.retryable_review_failure = False
            try:
                result = await self.resume(after_investigation=True)
            except Exception as exc:
                if not is_retryable_model_error(exc):
                    raise
                g.record("runtime", "batch_review_interrupted", error=type(exc).__name__)
                return None
            # A swallowed retryable model failure leaves fields unconfirmed. The same
            # selection must be allowed to retry once the model is available again.
            if not self.retryable_review_failure:
                self.reviewed_selection = selected
            return result

    async def resume(self, *, after_investigation=False):
        """Rebuild the outstanding queue from current evidence bindings."""
        g = self.gateway
        document = confirmations.load_document(g.store, g.task)
        digest = coverage.selection_digest(g.store, g.task)
        if not document["batches"] or json.loads(g.receipt.read_bytes()).get("string_count_digest") != digest:
            return
        top = g.store.read_artifact(g.task, "topology")
        ledger = g.store.read_artifact(g.task, "units")
        systems = top.get("system_inverters")
        if not systems or any(u["kind"] != "page" for u in ledger["units"]):
            return
        confirmations.validate_document(document, ledger)
        document = confirmations.prune_stale_relation_decisions(document, top, ledger=ledger)
        for batch in document["batches"]:
            if any("binding" not in d for d in batch["decisions"]):
                return
            confirmations.validate_relation_decisions(batch["decisions"], top, ledger=ledger, batch=batch)
        self.retained = document
        done = set(confirmations.unique_decisions(document))
        g.record("runtime", "resume_relation_review", retained=len(done))
        result = g.store.read_artifact(g.task, "result")
        reverse = result["reverse_check"]
        has_diagrams = all(d.get("diagram_rows") for d in systems)
        if not digest or result["open_issues"]:
            if not has_diagrams and not after_investigation:
                await self.review_access_booklet(top, ledger)
            return
        if (not reverse["strings"] or reverse["membership_supported"] != reverse["strings"]
                or has_diagrams and reverse["label_bindings_supported"] != reverse["strings"]):
            return
        pages = _pack(top)
        remaining = {uid for uid, _ in _batches(pages, done)}
        covered = {uid for b in document["batches"] for uid in b["unit_ids"]}
        diagrams = {d["diagram_rows"][0]["source_ref"]["unit_id"] for d in systems
                    if has_diagrams and d["source_refs"][0]["unit_id"] in remaining}
        if None in pages:
            return
        references = sorted(g.units - covered - remaining - diagrams)
        observations = []
        if references:
            units = [u for u in ledger["units"] if u["unit_id"] in references]
            if not await self.originals([unit for unit in units if not self.views[unit["unit_id"]]]):
                return
            bases = await self.survey_references(references, pages, sorted(diagrams), ledger)
            if bases is None:
                return
            observations.extend(bases)
        return await self.confirm_pages(top, ledger, {}, observations, references, done)

    async def diagram_view(self, device):
        rows = device["diagram_rows"]
        unit = rows[0]["source_ref"]["unit_id"]
        x, y, r, _ = rows[0]["source_ref"]["bbox"]
        width = r-x
        bbox = [x, y-width*.12, r, rows[-1]["source_ref"]["bbox"][3]+width*.08]
        reply = await self.crop(unit, bbox, 2)
        if not reply:
            return None
        self.refs[unit].extend(json.loads(b["text"])["source_ref"] for b in reply if b["type"] == "text")
        return reply

    async def review_access(self, top, ledger, done=(), *, observations=(), references=()):
        source = top.get("source") or {}
        if not source.get("mppt_inventory") or not source.get("terminal_inventory") or not source.get("access_tables"):
            return
        issues = self.gateway.store.read_artifact(self.gateway.task, "issues")["issues"]
        blocked: set[str] = set()
        for issue in issues:
            if issue["status"] == "open":
                blocked.update(issue.get("string_ids") or [])
                if issue.get("string_id"):
                    blocked.add(issue["string_id"])
        self.partial_access = True
        await self.confirm_pages(top, ledger, {}, list(observations), references, done, blocked=blocked)

    async def read_ports(self, uid, inverter, rows):
        expected = _occupied_ports(rows)
        if expected is None:
            return None
        areas = [r[key]["bbox"] for r in rows for key in ("source_ref", "usage_source_ref") if r.get(key)]
        left, top, right, bottom = zip(*areas)
        bbox = [max(0, min(left)-4), max(0, min(top)-2), max(right)+4, max(bottom)+2]
        blocks = await self.crop(uid, bbox, 4)
        if not blocks:
            return None
        answer = await self.ask(
            '独立读取本表格截图，按从上到下顺序列出右侧组串编号单元格有文字的全部PV端子编号。'
            '排除空白行，组串编号印错或重复仍按非空行计。仅返回JSON对象，ports为端子字符串数组，保留前导零。',
            [uid], blocks)
        if answer.get("ports") != expected:
            self.finding = dict(unit_id=uid, inverter_id=inverter, expected=expected, answer=answer)
            return None
        self.refs[uid].extend(json.loads(b["text"])["source_ref"] for b in blocks if b["type"] == "text")
        return expected

    def retained_keys(self, top, ledger):
        if self.retained is None:
            return set()
        current = confirmations.prune_stale_relation_decisions(self.retained, top, ledger=ledger)
        return set(confirmations.unique_decisions(current))

    async def review_access_booklet(self, top, ledger):
        self.partial_access = True
        if await self.review_tables(top, ledger):
            return
        if self.latest is not None and "error" in self.latest:
            return
        await self.review_access(top, ledger, self.retained_keys(top, ledger))

    async def review_tables(self, top, ledger):
        source = top.get("source") or {}
        if (not source.get("access_tables") or not source.get("terminal_inventory") or not source.get("mppt_inventory")
                or not ledger.get("units")):
            return False
        g = self.gateway
        reverse = g.store.read_artifact(g.task, "result")["reverse_check"]
        if not top["strings"] or reverse["membership_supported"] != len(top["strings"]):
            return False
        groups = _issue_groups(g.store.read_artifact(g.task, "issues")["issues"])
        if any(not page or not all(i["can_defer"] for i in issues) for (page, _), issues in groups.items()):
            return False
        ports = defaultdict(list)
        for row in source["terminal_inventory"]:
            ports[row["source_ref"]["unit_id"], row["inverter_id"]].append(row)
        counts = {}
        keys = list(ports)
        for start in range(0, len(keys), 3):
            part = keys[start:start+3]
            answers = await _read_group(self.read_ports(uid, name, ports[uid, name]) for uid, name in part)
            for (uid, name), answer in zip(part, answers, strict=True):
                if answer is None:
                    return False
                counts[uid + "/" + name] = answer
        total = sum(map(len, counts.values()))
        if total != len(top["strings"]):
            self.finding = dict(occupied_ports=counts, extracted_strings=len(top["strings"]))
            return False
        pages = _pack(top)
        if None in pages or not await self.originals(ledger["units"]):
            return False
        references = [uid for uid in self.views if uid not in pages]
        tables = sorted({uid for uid, _ in ports})
        observations = ["原图接入表非空端子 " + json.dumps(counts, ensure_ascii=False)]
        bases = await self.survey_references(references, pages, tables, ledger)
        if bases is None:
            return False
        observations.extend(bases)
        uid = tables[0]
        result = await self.tool("record_string_count", dict(
            unit_id=uid, source_ref=self.refs[uid][0], count=total, basis=observations[0]))
        if isinstance(result, dict) and "error" in result:
            return False
        self.string_refs = {s["string_id"]: s["source_ref"] for s in top["strings"]}
        corrections = await self.investigate_issues(groups)
        return await self.apply_review(corrections, ledger, {}, observations, references)

    async def survey_references(self, references, pages, diagrams, ledger):
        chunks = [references[n:n+5] for n in range(0, len(references), 5)]
        observations = []
        for start in range(0, len(chunks), 3):
            bases = await _read_group(self.survey(chunk, pages, diagrams, ledger) for chunk in chunks[start:start+3])
            if not all(bases):
                return None
            observations.extend(bases)
        return observations

    async def survey(self, references, pages, diagrams, ledger):
        survey = await self.ask(
            f'已覆盖接线页{list(pages)}，系统图页{diagrams}。只检查本次所附参考页{references}本身。'
            '若参考页本身画出逐串组件接线平面图，列出其页码。目录中提到的其他图纸不计入。'
            '仅返回JSON，missed_wiring为遗漏页码数组，basis为以所附页码为键、图纸用途为值的字典。'
            '每页单列，不加总评。', references)
        covered = {str(u["source_ref"]["page"]) for u in ledger["units"] if u["unit_id"] in pages}
        basis = _survey_basis(survey, covered, references)
        if not basis and survey.get("missed_wiring") == []:
            retry = await self.ask(
                f'重新核对所附页码{references}，仅返回JSON对象。missed_wiring列出包含逐串组件接线平面图的页码数组，'
                'basis必须为字典，键与所附页码逐一相同，每项给出该页用途。', references)
            basis = _survey_basis(retry, covered, references)
            survey = retry
        if not basis:
            self.finding = survey
        return basis

    async def review(self, *, reverse_complete=True):
        g = self.gateway
        ledger = g.store.read_artifact(g.task, "units")
        if any(u["kind"] != "page" for u in ledger["units"]):
            return
        top = g.store.read_artifact(g.task, "topology")
        systems = top.get("system_inverters")
        if not systems:
            return
        if not all(d.get("diagram_rows") for d in systems):
            await self.review_access_booklet(top, ledger)
            return
        if not reverse_complete:
            return
        pages = _pack(top)
        groups = _issue_groups(g.store.read_artifact(g.task, "issues")["issues"])
        if None in pages or any(uid not in pages or not all(i["can_defer"] for i in group)
                                for (uid, _), group in groups.items()):
            return
        if not await self.originals(ledger["units"]):
            return
        diagrams = sorted({d["diagram_rows"][0]["source_ref"]["unit_id"] for d in systems})
        references = [uid for uid in self.views if uid not in pages and uid not in diagrams]
        observations = []
        if references:
            basis = await self.survey(references, pages, diagrams, ledger)
            if not basis:
                return
            observations.append(basis)
        total = 0
        originals = defaultdict(list)
        groups_to_read = []
        for unit in diagrams:
            devices = [d for d in systems if d["diagram_rows"][0]["source_ref"]["unit_id"] == unit]
            for start in range(0, len(devices), 3):
                group = []
                for d in devices[start:start+3]:
                    rows = d["diagram_rows"]
                    reply = await self.diagram_view(d)
                    if not reply:
                        return
                    originals[d["source_refs"][0]["unit_id"]].extend(reply)
                    group.append((d["inverter_id"], [row["code"] for row in rows], reply))
                groups_to_read.append((unit, group))
        for start in range(0, len(groups_to_read), 3):
            chunk = groups_to_read[start:start+3]
            counts = await _read_group(self.transcribe(unit, group) for unit, group in chunk)
            for (unit, _), count in zip(chunk, counts, strict=True):
                if count is None:
                    return
                total += sum(count.values())
                observations.append(unit + " 逐台接线行 " + json.dumps(count))
        if total != len(top["strings"]):
            return
        result = await self.tool("record_string_count", dict(unit_id=diagrams[0], source_ref=self.refs[diagrams[0]][0],
                                 count=total, basis="\n".join(observations)))
        if isinstance(result, dict) and "error" in result:
            return
        if not await self.resolve_parent(groups):
            return
        groups = _issue_groups(g.store.read_artifact(g.task, "issues")["issues"])
        if any(uid not in pages or not all(i["can_defer"] for i in group) for (uid, _), group in groups.items()):
            return
        corrections = await self.investigate_issues(groups)
        await self.apply_review(corrections, ledger, originals, observations, references)

    async def investigate_issues(self, groups):
        async def review_page(uid):
            try:
                return await self.review_issues(uid, groups)
            except Exception as exc:
                if not is_retryable_model_error(exc):
                    raise
                self.retryable_review_failure = True
                self.issue_failure(uid, {}, {"error": type(exc).__name__})
                return None

        corrections = []
        self.issue_findings.clear()
        issue_pages = list(dict.fromkeys(page for page, _ in groups))
        for start in range(0, len(issue_pages), 3):
            results = await _read_group(review_page(uid) for uid in issue_pages[start:start+3])
            for result in results:
                if result is not None:
                    corrections.extend(result)
        if self.issue_findings:
            self.finding = dict(issues=list(self.issue_findings))
        return corrections

    async def apply_review(self, corrections, ledger, originals, observations, references):
        result = await self.tool("extract", {"config": {"corrections": corrections}})
        self.latest = result
        if "error" in result:
            self.finding = dict(error=result["error"], last=self.finding)
            return False
        current = self.gateway.store.read_artifact(self.gateway.task, "topology")
        ledger = self.gateway.store.read_artifact(self.gateway.task, "units")
        done = self.retained_keys(current, ledger)
        if result["open_issues"] or self.issue_findings:
            self.finding = dict(open_issues=result["open_issues"], last=self.finding)
            await self.review_access(current, ledger, done, observations=observations, references=references)
            return True
        await self.confirm_pages(current, ledger, originals, observations, references, done)
        return True

    async def confirm_pages(self, current, ledger, originals, observations, references, done=(), *, blocked=None):
        g = self.gateway
        systems = current["system_inverters"]
        pages = _pack(current)
        if None in pages or set(required_relation_decisions(current)) != {
            (row["uid"], field) for records in pages.values() for _, fields in records for row, field in fields
        }:
            return
        if blocked is not None:
            pages = {uid: [entry for entry in records if _ready_access(entry, blocked)]
                     for uid, records in pages.items()}
        batches = list(_batches(pages, done, by_inverter=True))
        self.labels = {(s["source_ref"]["unit_id"], s["string_id"]): s["label_text"]
                       for s in current["strings"] if s.get("label_text")}
        if current["strings"]:
            for issue in g.store.read_artifact(g.task, "issues")["issues"]:
                if issue.get("string_id") and issue.get("resolution"):
                    page = (issue.get("source_ref") or {}).get("unit_id")
                    self.issue_observations[page, issue["string_id"]].add(issue["resolution"])
        self.bounds = {u["unit_id"]: u["signals"]["bounds"] for u in ledger.get("units", [])}
        if self.bounds:
            self.locators = {(r["target_object"], r["field"]): r["source_refs"]
                             for r in confirmations.relation_confirmation_requirements(current, ledger)}
        rejected = []
        commit = asyncio.Lock()

        async def review_and_save(uid, records, dispute=None):
            async def split(left, right, reason):
                first = await review_and_save(uid, left, reason)
                second = await review_and_save(uid, right, reason)
                return first is not False and second is not False

            try:
                refs: list[dict] = []
                reviewed = await self.review_batch(uid, records, systems, originals, dispute, split, refs)
                if isinstance(reviewed, bool):
                    return reviewed
            except Exception as exc:
                if not is_retryable_model_error(exc):
                    raise
                self.retryable_review_failure = True
                g.record("runtime", "batch_review_interrupted", unit_id=uid, error=type(exc).__name__)
                rejected.append(dict(unit_id=uid, error=type(exc).__name__,
                                     targets=[facts[0] for facts, _ in records]))
                return None
            if reviewed is None:
                rejected.append(dict(unit_id=uid, relations=[(row["uid"], field)
                                                           for _, fields in records for row, field in fields]))
                return True
            async with commit:
                units, reason = reviewed
                if observations:
                    units = list(dict.fromkeys([*units, *references]))
                    refs.extend(ref for u in references for ref in self.refs[u])
                self.budget.reserve_tool_call("lead")
                confirmed = await g.confirm_booklet(
                    unit_ids=units, region_ids=[r["region_id"] for r in ledger["regions"] if r["unit_id"] == uid],
                    source_refs=refs,
                    observation="\n".join([*observations, reason]), decisions=list(_decisions(records)))
                self.budget.after_tool_call("lead", "confirm_booklet", confirmed)
                if "error" in confirmed:
                    g.record("lead", "batch_rejected", detail=confirmed["error"])
                    return False
                observations.clear()
                return True

        for start in range(0, len(batches), 3):
            saved = await _read_group(review_and_save(uid, records) for uid, records in batches[start:start+3])
            if False in saved:
                return
            if all(result is None for result in saved):
                self.finding = dict(rejected=rejected, remaining_batches=len(batches)-start-len(saved))
                return
        if blocked is not None:
            self.finding = dict(partial_access_review=True, rejected=rejected,
                                blocked_strings=sorted(blocked), last=self.finding)
            return
        if rejected:
            self.finding = dict(rejected=rejected, last=self.finding)
            return
        self.budget.reserve_tool_call("lead")
        delivery = await g.request_delivery("逐页核实系统图与组件接线图，保留有原图证据的未决关系")
        self.budget.after_tool_call("lead", "request_delivery", delivery)
        return delivery


def _ready_access(entry, blocked):
    facts, fields = entry
    row, field = fields[0]
    if field == "target":
        return row[field]["status"] == "confirmed" and all(facts)
    return (facts[0] not in blocked and series_path_proof(row) is not None
            and all(facts[2:6]) and all(r[k]["status"] == "confirmed" for r, k in fields))


def _parent(entry):
    facts, fields = entry
    if fields[0][1] == "target":
        return facts[-1]
    return facts[2] if len(facts) > 2 else None


def _batches(pages, done=(), *, by_inverter=False):
    for uid, records in pages.items():
        if done:
            records = [(facts, [(row, field) for row, field in fields if (row["uid"], field) not in done])
                       for facts, fields in records]
            records = [entry for entry in records if entry[1]]
        groups = defaultdict(list)
        for entry in records:
            facts, fields = entry
            inventory = fields[0][1] == "target"
            parent = _parent(entry) if by_inverter else None
            groups[inventory, len(facts), parent].append(entry)
        for (inventory, _, _), group in sorted(groups.items(), key=lambda item: not item[0][0]):
            limit = 16 if inventory else 8
            for start in range(0, len(group), limit):
                yield uid, group[start:start+limit]
