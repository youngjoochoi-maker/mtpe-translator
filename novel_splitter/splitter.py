"""
splitter.py
-----------
문서를 여러 분권(chunk)으로 나누는 로직.

문서는 '블록(Block) 리스트'로 주어지며(문단/표), 각 분권도 블록 리스트다.
splitter 는 이 블록 리스트들의 리스트를 반환한다.

세 가지 분권 방식을 지원한다.
1) 구분자 기준 : 특정 문자열로 시작하는 '문단'에서 분권 (표는 경계로 쓰지 않음)
2) 글자수 기준 : 누적 글자수가 기준 이상이 되면 분권(블록 경계에서만)
3) 단어수 기준 : 누적 단어수가 기준 이상이 되면 분권(블록 경계에서만)
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable, List

from .blocks import Block, ParagraphBlock, TableBlock
from .counter import Counter

# 문장 종료 부호(마침표/물음표/느낌표/말줄임표, 전각 포함) + 뒤따르는 닫는 따옴표·괄호.
# 이 패턴으로 문단을 문장 단위로 나눈다(문장 중간은 절대 자르지 않기 위함).
#
# 핵심: 종료 부호 '뒤에 공백 또는 문장 끝'이 와야만 문장 경계로 인정한다((?=\s|$)).
# 이렇게 하지 않으면 소수점(3.5), 천단위 숫자(1,200.50), 약어·URL(Mr.Kim,
# www.site.com) 의 마침표를 문장 끝으로 오인해 숫자/단어 중간을 잘라버린다.
_SENTENCE_END_RE = re.compile(r'[.!?…。！？]+["\'”’」』)\]]*(?=\s|$)\s*')


def split_sentences(text: str) -> List[str]:
    """
    문단 텍스트를 문장 리스트로 나눈다.
    각 조각은 종료 부호와 뒤 공백까지 포함하므로, 이어 붙이면 원문이 그대로 복원된다.
    종료 부호가 없으면 전체가 한 문장이 된다.
    """
    if not text:
        return []
    sentences: List[str] = []
    start = 0
    for m in _SENTENCE_END_RE.finditer(text):
        end = m.end()
        sentences.append(text[start:end])
        start = end
    if start < len(text):
        sentences.append(text[start:])
    return sentences


def _sub_paragraph(block: ParagraphBlock, start: int, end: int, partition: bool) -> ParagraphBlock:
    """
    문단 block 의 글자 [start, end) 만 가진 새 문단 블록을 만든다.
    원본 docx 위치(src)와 원문 글자 범위(span)를 함께 기록해,
    writer 가 원본 XML 에서 그 부분만 잘라 메모·서식을 보존할 수 있게 한다.
    """
    base = block.span[0] if block.span else 0
    return ParagraphBlock(
        text=block.text[start:end],
        src=block.src,
        span=(base + start, base + end),
        partition=partition,
    )


def _with_memo(block: Block, before=(), after=()) -> Block:
    """
    결과에서 빠지는 구분자 줄(원본 src 번호)의 메모를 block 앞/뒤에 옮겨 달도록 표시한
    복사본을 돌려준다(원본 블록은 바꾸지 않음). 원본 위치(src)가 없는 줄(txt)은 무시.
    """
    before = [s for s in before if s is not None]
    after = [s for s in after if s is not None]
    if not (before or after) or not hasattr(block, "memo_before"):
        return block
    return replace(
        block,
        memo_before=list(block.memo_before) + before,
        memo_after=list(block.memo_after) + after,
    )


class Splitter:
    """분권 전략을 모아둔 클래스."""

    def __init__(self) -> None:
        self._counter = Counter()

    # ------------------------------------------------------------------ #
    # 1) 구분자 기준
    # ------------------------------------------------------------------ #
    def split_by_separator(
        self,
        blocks: List[Block],
        separator: str,
        include_separator: bool = True,
        remove_separator: bool = False,
        position: str = "start",
    ) -> List[List[Block]]:
        """
        구분자가 있는 문단을 기준으로 분권한다.

        Parameters
        ----------
        blocks : 원본 블록 리스트
        separator : 분권 기준 문자열 (예: 'Chapter', '###', '===')
        include_separator : 구분자 문단을 결과 파일에 포함할지 여부
        remove_separator : 구분자 '문자열'만 제거할지 여부
            - position='start' : '###제목' -> '제목'
            - position='end'   : '마지막 문장.###' -> '마지막 문장.'
        position : 구분자 위치
            - 'start'(앞) : 구분자로 '시작하는' 줄부터 '새 화'가 시작된다.
                            (예: 각 화 제목이 '제1화'처럼 맨 앞에 오는 경우)
            - 'end'(뒤)   : 구분자로 '끝나는' 줄이 '그 화의 마지막'이 된다.
                            (예: 각 화 끝에 '###' 또는 '(다음화에 계속)' 같은
                             구분자가 붙는 경우)

        Notes
        -----
        - 표(TableBlock)는 대표 텍스트가 없으므로 절대 분권 경계가 되지 않는다.
        - start: 첫 구분자 이전 내용이 있으면 그 부분도 하나의 분권(머리말)이 된다.
        - end  : 마지막 구분자 이후 내용이 있으면 그 부분도 하나의 분권이 된다.
        """
        if not separator:
            raise ValueError("구분자를 입력하세요.")

        if position == "end":
            chunks = self._split_sep_end(
                blocks, separator, include_separator, remove_separator
            )
        else:
            chunks = self._split_sep_start(
                blocks, separator, include_separator, remove_separator
            )

        # 내용이 없는 빈 분권(빈 파일이 되는 경우)은 제거한다.
        chunks = [c for c in chunks if any(b.count_text().strip() for b in c)]
        if not chunks:
            chunks = [list(blocks)]
        return chunks

    # -- 구분자가 화의 '앞(시작)'에 오는 경우 ----------------------------- #
    def _split_sep_start(
        self, blocks, separator, include_separator, remove_separator
    ) -> List[List[Block]]:
        chunks: List[List[Block]] = []
        current: List[Block] = []
        # 버린 구분자 줄(원본 위치) — 그 줄의 메모를 다음 화 첫 블록 앞에 옮겨 단다
        pending: List[int] = []

        def add(b: Block) -> None:
            nonlocal pending
            if pending:
                b = _with_memo(b, before=pending)
                pending = []
            current.append(b)

        for block in blocks:
            # 문단이면서 구분자로 '시작'하면 새 화의 경계
            is_boundary = (
                isinstance(block, ParagraphBlock)
                and block.text.lstrip().startswith(separator)
            )
            if is_boundary:
                if current:
                    chunks.append(current)
                current = []
                if include_separator:
                    if remove_separator:
                        stripped = self._strip_separator_start(block.text, separator)
                        # 남는 글자는 원문 줄의 뒷부분 → 원본 위치(span)를 같이 넘겨
                        # 메모·서식이 그대로 남게 한다(글자 아닌 요소는 모두 유지).
                        cut = len(block.text) - len(stripped)
                        add(_sub_paragraph(block, cut, len(block.text), partition=False))
                    else:
                        add(block)
                else:
                    # include_separator=False 이면 구분자 줄은 버린다(메모는 다음 블록으로).
                    pending.append(block.src)
            else:
                add(block)

        if current:
            chunks.append(current)
        if pending and chunks and chunks[-1]:
            # 맨 끝 구분자 뒤에 내용이 없으면 마지막 화 끝에 단다
            chunks[-1][-1] = _with_memo(chunks[-1][-1], after=pending)
        if not chunks:
            chunks = [list(blocks)]
        return chunks

    # -- 구분자가 화의 '뒤(끝)'에 있는 경우 ------------------------------- #
    def _split_sep_end(
        self, blocks, separator, include_separator, remove_separator
    ) -> List[List[Block]]:
        # 구분자가 '들어있는' 줄이면 그 줄을 통째로 화의 마지막(경계)으로 본다.
        # 구분자 뒤에 숫자든 글자든 무엇이 와도 인식한다.
        #   예) '문장.@1', '@2', '@1화', '문장.@1화 부제', '문장###' 모두 경계.
        # 참고: 이메일처럼 본문 중간에 구분자(@)가 들어간 줄도 경계가 되므로,
        #       구분자는 본문에 안 나오는 고유 문자열을 쓰는 것이 좋다.
        chunks: List[List[Block]] = []
        current: List[Block] = []
        # 화 첫머리에서 버린 마커 줄(앞 화가 비어 붙일 곳이 없을 때) → 다음 블록 앞에
        pending: List[int] = []

        def add(b: Block) -> None:
            nonlocal pending
            if pending:
                b = _with_memo(b, before=pending)
                pending = []
            current.append(b)

        def drop(b: Block) -> None:
            """구분자 줄을 결과에서 뺄 때: 그 줄의 메모를 이 화 마지막 블록 뒤에 옮겨 단다."""
            if current:
                current[-1] = _with_memo(current[-1], after=[b.src])
            else:
                pending.append(b.src)

        for block in blocks:
            # 문단이 구분자를 '포함'하면 그 줄이 현재 화의 마지막
            is_boundary = (
                isinstance(block, ParagraphBlock)
                and separator in block.text
            )
            if is_boundary:
                if include_separator:
                    if remove_separator:
                        # 마지막 구분자부터 줄 끝(마커)까지 제거, 앞쪽 본문은 유지
                        idx = block.text.rfind(separator)
                        stripped = block.text[:idx].rstrip()
                        if stripped.strip():
                            add(_sub_paragraph(block, 0, len(stripped), partition=False))
                        else:
                            drop(block)  # 마커만 있던 줄은 통째로 빠짐
                    else:
                        add(block)
                else:
                    # include_separator=False 이면 구분자 줄은 통째로 버린다.
                    drop(block)
                # 이 줄로 현재 화가 끝났으므로 확정
                if current:
                    chunks.append(current)
                    current = []
            else:
                add(block)

        # 마지막 구분자 이후 남은 내용도 하나의 분권으로
        if current:
            chunks.append(current)
        if pending and chunks and chunks[-1]:
            chunks[-1][-1] = _with_memo(chunks[-1][-1], after=pending)
        if not chunks:
            chunks = [list(blocks)]
        return chunks

    @staticmethod
    def _strip_separator_start(line: str, separator: str) -> str:
        """줄 앞쪽의 공백과 구분자를 제거하고 나머지를 반환한다. '  ###제목' -> '제목'"""
        stripped = line.lstrip()
        if stripped.startswith(separator):
            return stripped[len(separator):].lstrip()
        return line

    @staticmethod
    def _strip_separator_end(line: str, separator: str) -> str:
        """줄 뒤쪽의 구분자와 공백을 제거하고 나머지를 반환한다. '문장.### ' -> '문장.'"""
        stripped = line.rstrip()
        if stripped.endswith(separator):
            return stripped[: len(stripped) - len(separator)].rstrip()
        return line

    # ------------------------------------------------------------------ #
    # 2) 글자수 기준
    # ------------------------------------------------------------------ #
    def split_by_char_count(
        self,
        blocks: List[Block],
        limit: int,
        with_spaces: bool = True,
    ) -> List[List[Block]]:
        """
        누적 글자수가 limit 이상이 되면 분권한다.
        블록(문단/표) 단위로만 자르므로 문장 중간에서 잘리지 않는다.

        Parameters
        ----------
        limit : 분권 기준 글자수 (예: 5000)
        with_spaces : True 면 공백포함 글자수, False 면 공백제외 글자수 기준
        """
        if limit <= 0:
            raise ValueError("글자수 기준은 1 이상이어야 합니다.")

        def measure_text(text: str) -> int:
            return (
                self._counter.count_chars_with_spaces(text)
                if with_spaces
                else self._counter.count_chars_without_spaces(text)
            )

        return self._accumulate(blocks, limit, measure_text)

    # ------------------------------------------------------------------ #
    # 3) 단어수 기준
    # ------------------------------------------------------------------ #
    def split_by_word_count(
        self,
        blocks: List[Block],
        limit: int,
    ) -> List[List[Block]]:
        """
        누적 단어수가 limit 이상이 되면 분권한다.
        블록(문단/표) 단위로만 자른다.
        """
        if limit <= 0:
            raise ValueError("단어수 기준은 1 이상이어야 합니다.")

        return self._accumulate(blocks, limit, self._counter.count_words)

    # ------------------------------------------------------------------ #
    # 공통: 누적 기반 분권 (문장 단위 보정)
    # ------------------------------------------------------------------ #
    @staticmethod
    def _accumulate(
        blocks: List[Block],
        limit: int,
        measure_text: Callable[[str], int],
    ) -> List[List[Block]]:
        """
        measure_text(문자열) 값을 누적하며 limit 이상이 되면 분권을 확정한다.

        핵심: 기준보다 큰 블록도 통째로 넘기지 않고 더 작은 단위에서 나눈다.
        덕분에 각 분권이 기준에 훨씬 가깝게 맞춰진다.

        - 문단(ParagraphBlock): '문장 경계'에서 나누되, 한 분권 안에 들어간
          같은 문단의 문장들은 다시 하나의 문단으로 합쳐 원본 구조를 보존한다.
          문장 중간은 절대 자르지 않는다.
        - 표(TableBlock): '행(row) 경계'에서 나누되, 한 분권 안에 들어간
          같은 표의 행들은 다시 하나의 표로 합쳐 표 구조를 보존한다.
          셀·행 중간은 자르지 않는다.
        - 그 외 쪼갤 수 없는 블록은 통째로 배치한다(불가피한 초과 허용).
        - 종료 부호 없는 매우 긴 한 문장/한 행은 자르지 않으므로 초과할 수 있다.
        """
        chunks: List[List[Block]] = []
        current: List[Block] = []
        pending_sents: List[str] = []       # 현재 문단에서 현재 분권에 쌓이는 문장들
        pending_rows: List[List[str]] = []  # 현재 표에서 현재 분권에 쌓이는 행들
        pending_row_idx: List[int] = []     # 그 행들의 원본 표 행 번호
        running = 0
        # 지금 나누는 원본 블록과, 그 문단에서 아직 분권에 안 넣은 글자의 시작 위치.
        # (원본 docx 의 메모·서식을 보존하려면 조각마다 원문 위치가 필요하다)
        cur_block: "Block | None" = None
        para_pos = 0

        def flush_para() -> None:
            """쌓인 문장들을 하나의 문단으로 합쳐 현재 분권에 넣는다."""
            nonlocal pending_sents, para_pos
            if pending_sents:
                joined = "".join(pending_sents)
                if cur_block is not None and len(joined) != len(cur_block.text):
                    # 문단 일부만 들어가는 조각: 원문 위치를 기록
                    current.append(
                        _sub_paragraph(cur_block, para_pos, para_pos + len(joined), partition=True)
                    )
                elif cur_block is not None:
                    current.append(cur_block)  # 문단 전체 → 원본 블록 그대로
                else:
                    current.append(ParagraphBlock(text=joined))
                para_pos += len(joined)
                pending_sents = []

        def flush_table() -> None:
            """쌓인 행들을 하나의 표로 합쳐 현재 분권에 넣는다."""
            nonlocal pending_rows, pending_row_idx
            if pending_rows:
                whole = cur_block is not None and len(pending_rows) == len(cur_block.rows)
                if whole:
                    current.append(cur_block)  # 표 전체 → 원본 블록 그대로
                else:
                    current.append(TableBlock(
                        rows=list(pending_rows),
                        src=getattr(cur_block, "src", None),
                        row_idx=list(pending_row_idx),
                    ))
                pending_rows = []
                pending_row_idx = []

        def close_chunk() -> None:
            """현재 분권을 확정하고 초기화한다(대기 중인 문단·표를 먼저 확정)."""
            nonlocal current, running
            flush_para()
            flush_table()
            if current:
                chunks.append(current)
            current = []
            running = 0

        for block in blocks:
            if isinstance(block, ParagraphBlock):
                flush_table()  # 블록 종류가 바뀌면 대기 중인 표를 먼저 확정
                cur_block, para_pos = block, 0
                sentences = split_sentences(block.text)
                if not sentences:
                    # 빈 줄(빈 문단)도 구조 보존을 위해 그대로 유지
                    sentences = [block.text]
                for sent in sentences:
                    pending_sents.append(sent)
                    running += measure_text(sent)
                    if running >= limit:
                        close_chunk()
                # 문단이 끝나면 남은 문장들을 하나의 문단으로 확정(문단 경계 보존)
                flush_para()

            elif isinstance(block, TableBlock):
                flush_para()  # 블록 종류가 바뀌면 대기 중인 문단을 먼저 확정
                cur_block = block
                for r_i, row in enumerate(block.rows):
                    pending_rows.append(row)
                    pending_row_idx.append(
                        block.row_idx[r_i] if block.row_idx else r_i
                    )
                    running += measure_text("\t".join(row))
                    if running >= limit:
                        close_chunk()
                # 표가 끝나면 남은 행들을 하나의 표로 확정(표 경계 보존)
                flush_table()

            else:
                # 알 수 없는 쪼갤 수 없는 블록: 통째로 배치
                flush_para()
                flush_table()
                cur_block = None
                current.append(block)
                running += measure_text(block.count_text())
                if running >= limit:
                    close_chunk()

        # 남은 내용(기준 미달)도 마지막 분권으로 추가
        close_chunk()

        return chunks
