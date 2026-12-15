"""
docx_copy.py
------------
원본 docx 를 '복사해서' 분권 파일을 만든다(2026-12-14).

예전 writer 는 블록의 글자만 꺼내 새 docx 를 만들어서
메모(댓글)·굵게/기울임·강조색·각주·그림·쪽 설정이 모두 사라졌다.
여기서는 원본 문서를 한 번 열어 두고, 분권마다 본문(body)만
그 분권에 해당하는 원본 XML 요소(복사본)로 바꿔 끼운 뒤 저장한다.
→ 스타일·머리글/바닥글·쪽 설정·각주·메모·그림이 원본 그대로 남는다.

- 문단 일부만 들어가는 조각(글자수 분권, 구분자 문자열 제거)은
  원문 글자 범위(span)만 남기고 나머지 글자를 지운다.
  서식(run 속성)은 남은 글자에 그대로 유지된다.
- 메모가 분권 경계에 걸치면 그 메모가 걸친 분권 모두에 메모를 남긴다
  (원본에서 메모 범위를 미리 계산해 두고, 분권 안에서 시작/끝/메모 표시 짝을 맞춘다).
- 메모 목록(comments.xml 등)은 그 분권에 실제로 달린 메모만 남긴다.
"""

from __future__ import annotations

import copy
from typing import Dict, List, Optional, Set

from lxml import etree

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
_W15 = "http://schemas.microsoft.com/office/word/2012/wordml"
_W16CID = "http://schemas.microsoft.com/office/word/2016/wordml/cid"
_W16CEX = "http://schemas.microsoft.com/office/word/2018/wordml/cex"
_XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"


def _w(tag: str) -> str:
    return f"{{{_W}}}{tag}"


_P, _R, _T, _PPR, _RPR = _w("p"), _w("r"), _w("t"), _w("pPr"), _w("rPr")
_TBL, _TR, _SECTPR, _HYPERLINK = _w("tbl"), _w("tr"), _w("sectPr"), _w("hyperlink")
_C_START, _C_END, _C_REF = _w("commentRangeStart"), _w("commentRangeEnd"), _w("commentReference")
_BM_START, _BM_END = _w("bookmarkStart"), _w("bookmarkEnd")
_ID = _w("id")


def _atom_text(el) -> Optional[str]:
    """
    run 안 요소의 '글자' 값. python-docx 의 Run.text 와 똑같이 센다
    (reader 가 python-docx 로 읽은 글자 위치와 맞아야 하므로).
    글자가 아닌 요소(그림·각주 표시·메모 표시·필드 등)는 None.
    """
    tag = el.tag
    if tag == _T:
        return el.text or ""
    if tag in (_w("tab"), _w("ptab")):
        return "\t"
    if tag == _w("cr"):
        return "\n"
    if tag == _w("noBreakHyphen"):
        return "-"
    if tag == _w("br"):
        return "\n" if el.get(_w("type")) in (None, "textWrapping") else ""
    return None


def _trim_paragraph(p, start: int, end: int, partition: bool, total: int) -> None:
    """
    문단 p(복사본)에서 글자 [start, end) 만 남긴다.
    partition=True  : 글자 아닌 요소도 위치에 따라 이 조각에 속할 때만 남긴다(글자수 분권).
    partition=False : 글자 아닌 요소는 모두 남긴다(구분자 문자열만 지울 때).
    """

    def keep_point(pos: int) -> bool:
        if not partition:
            return True
        # 마지막 조각은 문단 끝 위치(pos == total)의 요소까지 가진다.
        return start <= pos < end or (end >= total and pos >= start)

    pos = 0

    def trim_run(r) -> None:
        nonlocal pos
        for el in list(r):
            if el.tag == _RPR:
                continue
            s = _atom_text(el)
            if s is None or s == "":
                if not keep_point(pos):
                    r.remove(el)
                continue
            st, en = pos, pos + len(s)
            if el.tag == _T:
                lo, hi = max(start, st), min(end, en)
                if lo >= hi:
                    r.remove(el)
                elif (lo, hi) != (st, en):
                    el.text = s[lo - st:hi - st]
                    el.set(_XML_SPACE, "preserve")
            elif not (start <= st < end):
                r.remove(el)  # 탭·줄바꿈 같은 1글자 요소
            pos = en

    def is_empty_run(r) -> bool:
        return all(c.tag == _RPR for c in r)

    for child in list(p):
        tag = child.tag
        if tag == _PPR:
            continue
        if tag == _R:
            trim_run(child)
            if is_empty_run(child):
                p.remove(child)
        elif tag == _HYPERLINK:
            for sub in list(child):
                if sub.tag == _R:
                    trim_run(sub)
                    if is_empty_run(sub):
                        child.remove(sub)
                elif not keep_point(pos):
                    child.remove(sub)
            if len(child) == 0:
                p.remove(child)
        elif not keep_point(pos):
            p.remove(child)


def _new(tag: str, cid: Optional[str] = None):
    el = etree.Element(_w(tag))
    if cid is not None:
        el.set(_ID, cid)
    return el


class DocxChunkWriter:
    """원본 docx 하나를 열어 두고, 분권(블록 리스트)마다 원본을 복사해 저장한다."""

    _AUX_RELTYPES = ("/commentsExtended", "/commentsIds", "/commentsExtensible")

    def __init__(self, source_path: str) -> None:
        from docx import Document as DocxDocument

        self.doc = DocxDocument(source_path)
        body = self.doc.element.body
        self.body = body
        # reader 와 같은 번호 체계: 본문 자식 요소 순서(src)
        self.orig: List = list(body.iterchildren())
        self.sect_pr = body.find(_SECTPR)

        # 메모 관련 파트(있을 때만). 분권마다 원래 목록으로 되돌린 뒤 필요한 것만 남긴다.
        self.comments_root = None      # comments.xml 루트(XmlPart)
        self.comments_orig: List = []
        self.comments_blob_part = None  # comments 가 XmlPart 가 아닐 때 (part, 원본 bytes)
        self.aux_parts = []            # (part, 원본 bytes) — commentsExtended 등
        self.note_ids: Set[str] = set()  # 각주/미주 안에 달린 메모(항상 유지)
        for rel in self.doc.part.rels.values():
            if rel.is_external:
                continue
            rt = rel.reltype
            part = rel.target_part
            if rt.endswith("/comments"):
                root = self._root_of(part)
                if root is not None:
                    self.comments_root = root
                    self.comments_orig = list(root)
                else:
                    self.comments_blob_part = (part, part.blob)
            elif rt.endswith(self._AUX_RELTYPES):
                self.aux_parts.append((part, part.blob))
            elif rt.endswith("/footnotes") or rt.endswith("/endnotes"):
                root = self._root_of(part)
                if root is None:
                    root = etree.fromstring(part.blob)
                for tag in (_C_START, _C_END, _C_REF):
                    for el in root.iter(tag):
                        self.note_ids.add(el.get(_ID))

        # 원본에서 메모마다 걸친 범위 [S, E] (위치 키 = (본문 요소 번호, 글자 위치 또는 표 행 번호))
        self.comment_spans = self._comment_spans()

    def _comment_spans(self) -> Dict[str, tuple]:
        marks: Dict[str, Dict[str, tuple]] = {}

        def note(el, key) -> None:
            kind = {_C_START: "s", _C_END: "e", _C_REF: "r"}.get(el.tag)
            if kind:
                marks.setdefault(el.get(_ID), {}).setdefault(kind, key)

        for idx, child in enumerate(self.orig):
            if child.tag == _P:
                pos = 0
                for c in child:
                    runs = [c] if c.tag == _R else (
                        list(c) if c.tag == _HYPERLINK else None)
                    if runs is None:          # 문단 바로 아래 메모 표시 등
                        for el in c.iter():
                            note(el, (idx, pos))
                        continue
                    for r in runs:
                        if r.tag != _R:
                            for el in r.iter():
                                note(el, (idx, pos))
                            continue
                        for el in r:
                            s = _atom_text(el)
                            if s:
                                pos += len(s)
                            else:
                                for sub in el.iter():
                                    note(sub, (idx, pos))
            elif child.tag == _TBL:
                for r_i, tr in enumerate(child.findall(_TR)):
                    for el in tr.iter():
                        note(el, (idx, r_i))
            else:
                for el in child.iter():
                    note(el, (idx, 0))
        spans = {}
        for cid, m in marks.items():
            S = m.get("s") or m.get("e") or m.get("r")
            E = m.get("r") or m.get("e") or m.get("s")
            spans[cid] = (S, E)
        return spans

    def _covered_ids(self, blocks) -> Set[str]:
        """원본 메모 범위가 이 분권의 블록(조각)과 겹치는 메모 id."""
        inf = float("inf")
        out: Set[str] = set()
        for block in blocks:
            src = getattr(block, "src", None)
            if src is None:
                continue
            el = self.orig[src] if 0 <= src < len(self.orig) else None
            if el is None:
                continue
            if el.tag == _TBL:
                rows = getattr(block, "row_idx", None)
                rows = range(len(el.findall(_TR))) if rows is None else rows
                lo_hi = [((src, r), (src, r)) for r in rows]
                for cid, (S, E) in self.comment_spans.items():
                    if any(S <= hi and E >= lo for lo, hi in lo_hi):
                        out.add(cid)
                continue
            span = getattr(block, "span", None)
            a, b = (0, inf) if span is None else span
            if span is not None and b >= len(self._para_text(el)):
                b = inf  # 문단 마지막 조각은 문단 끝 위치까지 포함
            for cid, (S, E) in self.comment_spans.items():
                if S < (src, b) and E >= (src, a):
                    out.add(cid)
        return out

    @staticmethod
    def _root_of(part):
        """XmlPart 면 파싱된 루트, 아니면 None."""
        return getattr(part, "_element", None)

    # ------------------------------------------------------------------ #
    def write(self, blocks, path: str) -> None:
        body = self.body
        for el in list(body):
            if el is not self.sect_pr:
                body.remove(el)

        adopt = []  # (요소, 빠진 구분자 줄 src 목록, 'before'|'after')
        for block in blocks:
            el = self._element_for(block)
            if el is None:
                # 원본 위치가 없는 블록(예외적): 예전처럼 글자로 새로 만든다(순서는 유지됨)
                block.write_docx(self.doc)
                continue
            if self.sect_pr is not None:
                self.sect_pr.addprevious(el)
            else:
                body.append(el)
            if getattr(block, "memo_before", None):
                adopt.append((el, block.memo_before, "before"))
            if getattr(block, "memo_after", None):
                adopt.append((el, block.memo_after, "after"))

        adopted = self._adopt_comments(adopt)
        kept = self._fix_comment_ranges(self._covered_ids(blocks) | adopted)
        self._drop_unpaired_bookmarks()
        self._prune_comments(kept | self.note_ids)
        self.doc.save(path)

    def _element_for(self, block):
        src = getattr(block, "src", None)
        if src is None or not (0 <= src < len(self.orig)):
            return None
        el = copy.deepcopy(self.orig[src])
        if el.tag == _P:
            span = getattr(block, "span", None)
            if span is not None:
                total = len(self._para_text(self.orig[src]))
                if span != (0, total):
                    _trim_paragraph(el, span[0], span[1], getattr(block, "partition", True), total)
        elif el.tag == _TBL:
            row_idx = getattr(block, "row_idx", None)
            if row_idx is not None:
                keep = set(row_idx)
                for i, tr in enumerate(el.findall(_TR)):
                    if i not in keep:
                        el.remove(tr)
        return el

    @staticmethod
    def _para_text(p) -> str:
        """python-docx Paragraph.text 와 같은 방식으로 문단 글자를 만든다."""
        out = []
        for child in p:
            runs = [child] if child.tag == _R else (
                child.findall(_R) if child.tag == _HYPERLINK else [])
            for r in runs:
                for el in r:
                    s = _atom_text(el)
                    if s:
                        out.append(s)
        return "".join(out)

    # ------------------------------------------------------------------ #
    def _fix_comment_ranges(self, covered: Set[str]) -> Set[str]:
        """
        분권 안의 메모 표시 짝을 맞춘다.
        - 메모 시작이 앞 분권에 있으면 → 이 분권 첫 문단 맨 앞에 시작 추가
        - 메모 끝/메모 표시가 뒤 분권에 있으면 → 이 분권 마지막 문단 끝에 추가
        covered: 원본 범위상 이 분권에 걸친 메모(표시가 하나도 안 들어온 가운데 분권 포함)
        반환: 이 분권에 달린 메모 id 집합
        """
        body = self.body
        starts = {e.get(_ID): e for e in body.iter(_C_START)}
        ends = {e.get(_ID): e for e in body.iter(_C_END)}
        refs = {e.get(_ID): e for e in body.iter(_C_REF)}
        ids = set(starts) | set(ends) | set(refs) | set(covered)
        if not ids:
            return ids
        paras = list(body.iter(_P))
        if not paras:
            return set()
        first_p, last_p = paras[0], paras[-1]

        for cid in ids:
            if cid not in starts:
                el = _new("commentRangeStart", cid)
                ppr = first_p.find(_PPR)
                if ppr is not None:
                    ppr.addnext(el)
                else:
                    first_p.insert(0, el)
            if cid not in refs:
                run = _new("r")
                run.append(_new("commentReference", cid))
                if cid in ends:
                    ends[cid].addnext(run)
                else:
                    last_p.append(_new("commentRangeEnd", cid))
                    last_p.append(run)
            elif cid not in ends:
                ref_run = refs[cid].getparent()
                ref_run.addprevious(_new("commentRangeEnd", cid))
        return ids

    def _adopt_comments(self, adopt) -> Set[str]:
        """
        결과에서 빠진 구분자 줄에 달려 있던 메모를 옆 문단으로 옮겨 단다(2026-12-15).
        - 'before'(앞 구분자 줄을 뺀 경우): 다음 화 첫 문단을 메모 범위로
        - 'after' (뒤 구분자/마커 줄을 뺀 경우): 그 화 마지막 문단을 메모 범위로
        메모가 빠진 줄에서 시작해 본문까지 이어지면, 없는 쪽 표시(시작 또는 끝)만 채운다.
        반환: 옮겨 단 메모 id 집합(메모 목록에서 지우지 않도록).
        """
        out: Set[str] = set()
        if not adopt or not self.comment_spans:
            return out
        body = self.body
        for el, srcs, where in adopt:
            paras = [el] if el.tag == _P else list(el.iter(_P))
            if not paras:
                continue
            p = paras[0] if where == "before" else paras[-1]
            for cid, (S, E) in self.comment_spans.items():
                if not any(S[0] <= s <= E[0] for s in srcs):
                    continue
                out.add(cid)
                if not any(e.get(_ID) == cid for e in body.iter(_C_START)):
                    st = _new("commentRangeStart", cid)
                    ppr = p.find(_PPR)
                    if ppr is not None:
                        ppr.addnext(st)
                    else:
                        p.insert(0, st)
                if not any(e.get(_ID) == cid for e in body.iter(_C_REF)):
                    end = next((e for e in body.iter(_C_END) if e.get(_ID) == cid), None)
                    if end is None:
                        end = _new("commentRangeEnd", cid)
                        p.append(end)
                    run = _new("r")
                    run.append(_new("commentReference", cid))
                    end.addnext(run)
        return out

    def _drop_unpaired_bookmarks(self) -> None:
        """분권 경계에서 짝이 끊긴 책갈피 시작/끝을 지운다."""
        body = self.body
        s_ids = {e.get(_ID) for e in body.iter(_BM_START)}
        e_ids = {e.get(_ID) for e in body.iter(_BM_END)}
        for tag, other in ((_BM_START, e_ids), (_BM_END, s_ids)):
            for el in list(body.iter(tag)):
                if el.get(_ID) not in other:
                    el.getparent().remove(el)

    def _prune_comments(self, keep_ids: Set[str]) -> None:
        """메모 목록을 이 분권에 달린 메모만 남기도록 정리한다."""
        root = self.comments_root
        if root is not None:
            root[:] = self.comments_orig  # 원래 목록으로 되돌린 뒤
        elif self.comments_blob_part is not None:
            root = etree.fromstring(self.comments_blob_part[1])
        else:
            return
        para_ids: Set[str] = set()
        for c in list(root):
            if c.get(_ID) in keep_ids:
                for p in c.iter(_P):
                    pid = p.get(f"{{{_W14}}}paraId")
                    if pid:
                        para_ids.add(pid)
            else:
                root.remove(c)
        if self.comments_root is None:
            self.comments_blob_part[0]._blob = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True)

        # commentsExtended / commentsIds / commentsExtensible: 남긴 메모 것만
        durable: Set[str] = set()
        parsed = []
        for part, blob in self.aux_parts:
            parsed.append((part, etree.fromstring(blob)))
        for part, aux in parsed:
            for el in list(aux):
                pid = el.get(f"{{{_W15}}}paraId") or el.get(f"{{{_W16CID}}}paraId")
                if pid is None:
                    continue
                if pid in para_ids:
                    d = el.get(f"{{{_W16CID}}}durableId")
                    if d:
                        durable.add(d)
                else:
                    aux.remove(el)
        for part, aux in parsed:
            for el in list(aux):
                d = el.get(f"{{{_W16CEX}}}durableId")
                if d is not None and el.get(f"{{{_W16CID}}}paraId") is None and d not in durable:
                    aux.remove(el)
            new_blob = etree.tostring(aux, xml_declaration=True, encoding="UTF-8", standalone=True)
            root_el = self._root_of(part)
            if root_el is not None:
                root_el[:] = list(aux)
            else:
                part._blob = new_blob
