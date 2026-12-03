"""Account-bound participant assessments backed by the production store.

Only assignment records returned for the authenticated account enter this UI.
The active draft is reloaded on independent reruns. Form callbacks commit before
rendering the next question, without an additional rerun; the verified receipt
is consumed once by that render. Report records are never persistently cached.
"""
from __future__ import annotations

import hashlib
from copy import deepcopy
from collections.abc import Mapping, MutableMapping
from datetime import date, datetime, timedelta, timezone
from html import escape
from time import time
from typing import Any

import streamlit as st

from tap.account_insights import TRANSFER_FACTORS
from tap.account_ui_kit import change_scale, change_summary, chip, foot, section, stat_tiles
from tap.config import LIKERT_OPTIONS
from tap.data import questions_for_factors
from tap.scoring import score_pre_post_responses, score_responses


PREFIX = "_tap_participant_"
LEARNING_INTEREST_LIMIT = 3  # account_store.MAX_LEARNING_INTERESTS
PHASE_LABELS = {"pre": "교육 전 검사", "post": "교육 후 검사"}
TRANSFER_ITEMS = (
    ("application_opportunity", "교육에서 배운 내용을 업무에 적용할 기회가 있었다."),
    ("supervisor_support", "상사·리더가 배운 내용을 적용하도록 지원했다."),
    ("resources_authority", "적용에 필요한 도구·정보·권한이 충분했다."),
    ("time_process_support", "업무시간과 프로세스가 새로운 방식을 적용하기에 적합했다."),
)
TRANSFER_LABELS = {
    1: "전혀 그렇지 않다", 2: "그렇지 않은 편이다", 3: "보통이다",
    4: "그런 편이다", 5: "매우 그렇다",
}
BARRIERS = (
    "적용 기회 부족", "상사·동료 지원 부족", "도구·정보·권한 부족",
    "시간·프로세스 제약", "특별한 방해요인 없음",
)


def _reset_scope(state: MutableMapping[str, Any], owner: str, assignment_id: str | None = None) -> None:
    """Discard all participant widgets when credentials or assignment change."""
    owner_changed = state.get(PREFIX + "owner") != owner
    assignment_changed = assignment_id is not None and state.get(PREFIX + "assignment") != assignment_id
    if not owner_changed and not assignment_changed:
        return
    keep = set() if owner_changed else {PREFIX + "owner", PREFIX + "selector"}
    for key in list(state):
        if str(key).startswith(PREFIX) and key not in keep:
            del state[key]
    state[PREFIX + "owner"] = owner
    if assignment_id is not None:
        state[PREFIX + "assignment"] = assignment_id


def _project_questions(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Use the assigned immutable text snapshot and verify its identity/hash."""
    selected = config.get("selected_factors")
    codes = config.get("question_snapshot_codes")
    if not isinstance(selected, list) or not selected or len(set(selected)) != len(selected):
        raise ValueError("배정된 프로젝트의 측정역량 설정을 확인해 주세요.")
    base = questions_for_factors(selected)
    questions = config.get("question_snapshot", base)
    expected = {str(q["question_code"]): q for q in base}
    if not isinstance(questions, list) or not questions or len(questions) != len(expected):
        raise ValueError("배정된 검사 문항 구성이 올바르지 않습니다. 교육담당자에게 문의해 주세요.")
    for question in questions:
        reference = expected.get(str(question.get("question_code"))) if isinstance(question, Mapping) else None
        if (reference is None or question.get("factor_code") != reference["factor_code"]
                or question.get("scoring_direction", "direct") != reference.get("scoring_direction", "direct")
                or not isinstance(question.get("revised_text"), str) or not question["revised_text"].strip()):
            raise ValueError("배정된 검사 문항 구성이 올바르지 않습니다. 교육담당자에게 문의해 주세요.")
    if {q["factor_code"] for q in questions} != set(selected):
        raise ValueError("현재 문항은행에서 배정된 역량을 찾을 수 없습니다.")
    question_by_code = {str(q["question_code"]): q for q in questions}
    if not isinstance(codes, list) or len(set(codes)) != len(codes) or set(codes) != set(question_by_code):
        raise ValueError("배정된 검사 문항이 현재 문항은행과 일치하지 않습니다.")
    snapshot = sorted((str(q["question_code"]), str(q["revised_text"]), str(q.get("scoring_direction", "direct"))) for q in questions)
    digest = hashlib.sha256("\n".join("|".join(parts) for parts in snapshot).encode("utf-8")).hexdigest()
    if config.get("question_snapshot_hash") != digest:
        raise ValueError("프로젝트 생성 이후 문항이 변경되었습니다. 교육담당자에게 문의해 주세요.")
    version = config.get("assessment_version")
    if version and version != f"TAP-1.0+{digest[:12]}":
        raise ValueError("검사 버전이 일치하지 않습니다. 교육담당자에게 문의해 주세요.")
    return [question_by_code[code] for code in codes]


def _checked_record(record: Any, assignment_id: str, phase: str, question_codes: set[str]) -> dict[str, Any] | None:
    if record is None:
        return None
    if not isinstance(record, Mapping) or str(record.get("assignment_id")) != assignment_id or record.get("phase") != phase:
        raise ValueError("검사 저장 결과의 배정 정보가 일치하지 않습니다.")
    payload = record.get("payload")
    if not isinstance(payload, Mapping) or not isinstance(record.get("completed"), bool):
        raise ValueError("검사 저장 결과를 확인하지 못했습니다.")
    responses = payload.get("responses", {})
    if not isinstance(responses, Mapping) or not set(responses) <= question_codes or any(type(v) is not int or not 0 <= v <= 5 for v in responses.values()):
        raise ValueError("저장된 검사 응답의 형식이 올바르지 않습니다.")
    if record["completed"] and set(responses) != question_codes:
        raise ValueError("완료된 검사에 누락된 응답이 있습니다. 교육담당자에게 문의해 주세요.")
    return dict(record)


# Who sees what, shown where the answering starts. Keep in step with the report access rules.
PRIVACY_NOTICE = ("결과는 본인만 봅니다. 회사 교육담당자에게는 5명 이상 모인 조직·부서 결과만 보이고 문항별 응답은 가지 않습니다. "
                  "KMA 운영 담당자는 운영과 문의 처리에 필요할 때만 개인 결과를 열며, 열람 기록이 남습니다. "
                  "응답은 교육 후 검사 마감일부터 1년이 지나면 지웁니다.")


class _AnswersSaved(ValueError):
    """The answers were saved but a later check failed; the message says so itself."""


def _error_message(action: str, exc: Exception) -> str:
    # Store validation errors contain useful user-facing messages. Unexpected
    # connection/runtime failures must not expose SQL or infrastructure details.
    detail = str(exc) if isinstance(exc, ValueError) else "잠시 후 다시 시도해 주세요. 계속되면 교육담당자에게 문의해 주세요."
    return " ".join(part for part in (action, detail) if part)


def _show_error(action: str, exc: Exception) -> None:
    st.error(_error_message(action, exc))


def _save(store: Any, token: str, assignment_id: str, phase: str, payload: dict[str, Any], completed: bool, codes: set[str], *, callback: bool = False, notify: bool = True) -> bool:
    try:
        receipt = _checked_record(store.save_assessment(token, assignment_id, phase, payload, completed), assignment_id, phase, codes)
        if receipt is None or receipt["completed"] is not completed or dict(receipt["payload"].get("responses", {})) != payload["responses"]:
            raise ValueError("저장 확인 응답이 일치하지 않아 다음 단계로 진행하지 않았습니다.")
        # From here the answers themselves were saved, so the message must not say they were not.
        if "current_question" in payload and receipt["payload"].get("current_question") != payload["current_question"]:
            raise _AnswersSaved("응답은 저장했지만 진행 위치를 확인하지 못해 이 문항에 머물렀습니다. '다음 문항'을 다시 눌러 주세요.")
        if phase == "post" and dict(receipt["payload"].get("post_transfer_responses", {})) != dict(payload.get("post_transfer_responses", {})):
            raise _AnswersSaved("역량문항 응답은 저장했지만 현업전이 응답이 저장됐는지 확인하지 못했습니다. 버튼을 다시 눌러 주세요.")
    except Exception as exc:
        action = "" if isinstance(exc, _AnswersSaved) else "응답을 저장하지 못했습니다."
        if callback:
            st.session_state.pop(PREFIX + "saved_record", None)
            st.session_state[PREFIX + "error"] = _error_message(action, exc)
        else:
            _show_error(action, exc)
        return False
    if callback:
        st.session_state[PREFIX + "saved_record"] = {
            "owner": st.session_state[PREFIX + "owner"], "record": deepcopy(receipt),
        }
    if notify:
        # After a final submit the assessment view itself says it was submitted; a second notice would repeat it.
        if completed:
            st.session_state.pop(PREFIX + "notice", None)
        else:
            st.session_state[PREFIX + "notice"] = "응답이 저장되었습니다. 다음에 로그인하면 이어서 참여할 수 있습니다."
    return True


def _choose_phase(phase: str) -> None:
    st.session_state[PREFIX + "phase"] = phase
    st.session_state[PREFIX + "focus"] = True


def _exit_focus() -> None:
    st.session_state[PREFIX + "focus"] = False


def _go_to_question(phase: str, cursor: int) -> None:
    st.session_state[PREFIX + phase + "_cursor"] = cursor


def _submit_question(store: Any, token: str, assignment_id: str, owner: str, phase: str, cursor: int,
                     question_code: str, codes: set[str]) -> None:
    """Save before Streamlit's automatic form rerun, never after an old render."""
    cursor_key = PREFIX + phase + "_cursor"
    # A queued click from an old project, account, phase, or question must not
    # overwrite the active draft or advance it a second time.
    if (st.session_state.get(PREFIX + "owner") != owner
            or st.session_state.get(PREFIX + "assignment") != assignment_id
            or st.session_state.get(PREFIX + "phase") != phase
            or st.session_state.get(cursor_key) != cursor):
        return
    choice = st.session_state.get(PREFIX + f"{phase}_response_{question_code}")
    if type(choice) is not int or choice not in LIKERT_OPTIONS:
        st.session_state[PREFIX + "error"] = "응답을 선택해 주세요. 수행 기회가 없었다면 0을 선택하세요."
        return
    st.session_state.pop(PREFIX + "saved_record", None)
    try:
        # Merge only this answer into the latest authorized server draft. A
        # form may have remained open while another browser saved other items.
        latest = _checked_record(store.load_assessment(token, assignment_id, phase), assignment_id, phase, codes)
        next_payload = _current_payload(latest, phase)
    except Exception as exc:
        st.session_state[PREFIX + "error"] = _error_message("현재 응답을 확인하지 못했습니다.", exc)
        return
    next_payload["responses"][question_code] = choice
    next_payload["current_question"] = cursor + 1
    next_payload["duration_seconds"] = max(0.0, time() - next_payload["started_at"])
    if _save(store, token, assignment_id, phase, next_payload, False, codes, callback=True, notify=False):
        st.session_state[cursor_key] = cursor + 1


def _current_payload(record: Mapping[str, Any] | None, phase: str) -> dict[str, Any]:
    saved = dict(record.get("payload", {})) if record else {}
    start_key = PREFIX + phase + "_started_at"
    if start_key not in st.session_state:
        st.session_state[start_key] = time()
    started = saved.get("started_at", st.session_state[start_key])
    if isinstance(started, bool) or not isinstance(started, (int, float)) or started <= 0:
        started = st.session_state[start_key]
    payload: dict[str, Any] = {
        "responses": dict(saved.get("responses", {})),
        "started_at": started,
        "duration_seconds": max(0.0, time() - started),
        "current_question": int(saved.get("current_question", 0)),
    }
    if phase == "post":
        payload["post_transfer_responses"] = dict(saved.get("post_transfer_responses", {}))
    return payload


def _render_transfer_answers(transfer: Mapping[str, Any]) -> None:
    """The participant's own transfer answers: four tiles, barrier chips and the applied example."""
    with section("my_transfer", "work_history", "내 현업전이 환경 응답", "교육 후 검사에서 답한 적용 여건. 역량 점수에는 넣지 않음", tone="soft"):
        tiles = []
        for code, label in TRANSFER_FACTORS:
            value = transfer.get(code)
            scored = type(value) is int and 1 <= value <= 5
            tiles.append((label, str(value) if scored else "—", TRANSFER_LABELS[value] if scored else "미응답",
                          value / 5 * 100 if scored else None, scored and value < 3))
        st.html(stat_tiles(tiles))
        if transfer.get("barriers"):
            st.html('<div class="tap-chip-row">' + "".join(
                chip(barrier, icon_name="check_circle" if barrier == "특별한 방해요인 없음" else "block",
                     tone="ok" if barrier == "특별한 방해요인 없음" else "warn") for barrier in transfer["barriers"]) + "</div>")
        if transfer.get("applied_content"):
            st.html('<div class="tap-sub">실제 업무에 적용한 교육 내용</div>'
                    f'<div class="tap-quote">{escape(str(transfer["applied_content"]))}</div>')


def _render_results(questions: list[dict[str, Any]], config: Mapping[str, Any], pre: Mapping[str, Any], post: Mapping[str, Any] | None = None,
                    *, download: Any = None) -> None:
    targets = config.get("target_means", {})
    pre_responses = pre["payload"]["responses"]
    if post is not None and post.get("completed"):
        from tap.account_reports import score_scale_rows

        results = score_pre_post_responses(questions, pre_responses, post["payload"]["responses"], targets)
        with section("my_report", "insights", "나의 교육 전후 리포트", "같은 문항에 교육 전후로 답한 역량별 변화"):
            if download is not None:
                download()
            # Same summary and scale as the report KMA opens, and the same bands as the PDF.
            st.html(change_summary([(r["factor_name_ko"], r["pre_score"], r["post_score"]) for r in results]))
            st.html(change_scale(score_scale_rows(results)))
            with st.expander("숫자 표로 보기", key=PREFIX + "my_report_table"):
                st.dataframe([
                    {"역량": r["factor_name_ko"], "교육 전(1~5)": r["pre_score"], "교육 후(1~5)": r["post_score"],
                     "관찰 변화": r["self_reported_change"], "공통 유효문항": r["paired_valid_items"], "문항 수": r["total_items"], "산출 상태": r["status"]}
                    for r in results
                ], hide_index=True, width="stretch")
            st.html(foot("교육 전후 모두 1~5로 답한 문항만 비교합니다. 0(수행 기회 없음)은 빼고, 공통 유효문항이 부족한 역량은 비웁니다. "
                         "자기보고로 관찰된 변화이며 교육의 인과효과를 뜻하지 않습니다."))
        transfer = post["payload"].get("post_transfer_responses", {})
        if transfer:
            _render_transfer_answers(transfer)
        _render_followup_courses(config, results, interests=pre["payload"].get("learning_interests"), transfer=transfer)
    else:
        results = score_responses(questions, pre_responses, targets, assessment_phase="pre")
        with section("my_pre", "insights", "나의 교육 전 검사 결과", "최근 8주 행동빈도(1~5). 교육 후 검사까지 마치면 같은 문항의 변화가 나옴"):
            st.dataframe([
                {"역량": r["factor_name_ko"], "행동빈도(1~5)": r["score_1_to_5"], "유효문항": r["valid_items"],
                 "수행 기회 없음": r["na_items"], "문항 수": r["total_items"], "산출 상태": r["status"]}
                for r in results
            ], hide_index=True, width="stretch")
            st.html(foot("0(수행 기회 없음)은 점수에 합산하지 않습니다. 유효응답이 부족한 역량은 산출하지 않습니다."))
            if download is not None:
                download()
        _render_followup_courses(config, results, phase="pre", interests=pre["payload"].get("learning_interests"))


def _render_followup_courses(config: Mapping[str, Any], results: list[dict[str, Any]], *, phase: str = "post",
                             interests: Any = None, transfer: Mapping[str, Any] | None = None) -> None:
    from tap.account_course_ui import render_course_cards, render_holds
    from tap.account_insights import HOLD_COPY, course_gap_counts, environment_holds, recommend_courses, weak_environment

    # Three competencies, each with one public course and one e-learning course; the participant's own wishes first.
    score_key = "post_score" if phase == "post" else "score_1_to_5"
    wanted = {str(code): 1 for code in interests or []}
    held = environment_holds(config, results, weak_environment(transfer)) if phase == "post" else []
    courses = recommend_courses(config, results, limit=6, score_key=score_key, interests=wanted,
                                hold={item["factor_code"] for item in held})
    phase_label = "교육 후" if phase == "post" else "교육 전"
    with section("my_courses", "school", "보완 학습 제안" if phase == "post" else "보완할 역량과 KMA 추천 과정",
                 f"{phase_label} 점수가 목표보다 0.2점 이상 낮은 역량과 KMA 과정(공개교육 · 이러닝). 본인 응답에 근거한 제안이니 수강 여부는 교육담당자와 상의",
                 tone="tint"):
        if held:
            render_holds(held, *HOLD_COPY["individual"])
        if not courses and held:
            return
        if not courses:
            # An empty list has three causes; only one of them means the scores are fine.
            scored, below = course_gap_counts(config, results, score_key)
            if not scored:
                st.info("비교할 수 있는 점수가 없어 추천 과정을 고르지 않았습니다.")
            elif not below:
                st.success("목표보다 0.2점 이상 낮은 역량이 없습니다."
                           + (" 지금처럼 실천하면서 적용 사례를 기록해 두세요." if phase == "post" else ""))
            else:
                st.info("목표보다 낮은 역량은 있지만 지금 추천할 수 있는 KMA 과정이 없습니다. 교육담당자와 상의해 주세요.")
            return
        render_course_cards(courses)
        from tap.course_schedule import schedule_basis
        st.html(foot("공개교육은 개강까지 7일 이상 남은 기수가 있는 과정만 보여 줍니다. " + schedule_basis()))


def _journey_html(assignment: Mapping[str, Any], config: Mapping[str, Any], pre_complete: bool, post_complete: bool) -> str:
    """Project card: title, phase chips and the four steps with the current one highlighted."""
    def window(phase: str) -> str:
        start, end = config.get(f"{phase}_start_date"), config.get(f"{phase}_end_date")
        return f"{start} ~ {end}" if start and end else "기간 미설정"
    steps = [("교육 전 검사", window("pre"), pre_complete, not pre_complete),
             ("교육 · 현업 적용", f"교육일 {config.get('training_date') or '미설정'}", pre_complete, False),
             ("교육 후 검사", window("post"), post_complete, pre_complete and not post_complete),
             ("나의 리포트", "두 검사를 마치면 열림" if not post_complete else "지금 볼 수 있음", False, post_complete)]
    journey = "".join(
        f'<div class="{"is-done" if done else "is-now" if now else ""}"><b>{index}</b><span>{escape(label)}<small>{escape(detail)}</small></span></div>'
        for index, (label, detail, done, now) in enumerate(steps, 1))
    chips = "".join(chip(f"{label} {'완료' if done else '미완료'}", icon_name="check_circle" if done else "radio_button_unchecked",
                         tone="ok" if done else "todo") for label, done in (("교육 전", pre_complete), ("교육 후", post_complete)))
    course = config.get("course_name") or assignment["project_name"]
    return (f'<div class="tap-proj"><div class="tap-proj__top"><div><div class="tap-proj__title">{escape(str(assignment["project_name"]))}</div>'
            f'<div class="tap-proj__cap">{escape(str(course))} · 교육일 {escape(str(config.get("training_date") or "미설정"))}</div></div>'
            f'<div class="tap-chip-row">{chips}</div></div><div class="tap-journey">{journey}</div></div>')


def _render_report_download(assignment: Mapping[str, Any], config: Mapping[str, Any], questions: list[dict[str, Any]],
                            pre: Mapping[str, Any], post: Mapping[str, Any], principal: Mapping[str, Any]) -> None:
    """Offer the participant's own pre/post PDF, built only from records loaded for this session."""
    from tap.account_reports import individual_report_pdf

    project = {"name": assignment.get("project_name"), "config": config,
               "company_name": assignment.get("company_name") or principal.get("company_name")}
    subject = " · ".join(str(part) for part in (principal.get("display_name") or "참여자", principal.get("login_id")) if part)
    st.download_button(
        "내 리포트 PDF 다운로드", icon=":material/download:", type="primary",
        data=lambda: individual_report_pdf(project, questions, pre["payload"]["responses"], post["payload"]["responses"], subject,
                                           interests=pre["payload"].get("learning_interests"),
                                           transfer=post["payload"].get("post_transfer_responses")),
        file_name="KMA_TAP_나의_전후_리포트.pdf", mime="application/pdf", on_click="ignore",
        key=PREFIX + f"own_report_pdf_{assignment.get('id')}",
    )
    st.caption("PDF에는 본인의 교육 전후 결과만 담깁니다. 개인 결과이니 보관과 공유에 유의해 주세요.")


def _render_pre_report_download(assignment: Mapping[str, Any], config: Mapping[str, Any], questions: list[dict[str, Any]],
                                pre: Mapping[str, Any], principal: Mapping[str, Any]) -> None:
    """Offer the participant's own pre-only PDF, built only from the record loaded for this session."""
    from tap.account_reports import individual_pre_report_pdf

    project = {"name": assignment.get("project_name"), "config": config,
               "company_name": assignment.get("company_name") or principal.get("company_name")}
    subject = " · ".join(str(part) for part in (principal.get("display_name") or "참여자", principal.get("login_id")) if part)
    st.download_button(
        "교육 전 리포트 PDF 다운로드", icon=":material/download:", type="secondary",
        data=lambda: individual_pre_report_pdf(project, questions, pre["payload"]["responses"], subject,
                                               interests=pre["payload"].get("learning_interests")),
        file_name="KMA_TAP_나의_교육전_리포트.pdf", mime="application/pdf", on_click="ignore",
        key=PREFIX + f"own_pre_report_pdf_{assignment.get('id')}",
    )
    st.caption("PDF에는 본인의 교육 전 결과만 담깁니다. 개인 결과이니 보관과 공유에 유의해 주세요.")


def _render_review(store: Any, token: str, assignment_id: str, phase: str, questions: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    codes = {q["question_code"] for q in questions}
    st.progress(1.0, text=f"{len(questions)}/{len(questions)} 역량문항 응답 완료")
    with st.expander("제출 전 내 응답 확인", expanded=True, key=PREFIX + "review_panel"):
        st.dataframe([
            {"문항": i + 1, "질문": q["revised_text"], "응답": LIKERT_OPTIONS[payload["responses"][q["question_code"]]]}
            for i, q in enumerate(questions)
        ], hide_index=True, width="stretch")
    st.button("역량문항 응답 수정", key=PREFIX + "review_back", on_click=_go_to_question, args=(phase, 0))
    if phase == "pre":
        names = {}
        for question in questions:
            names.setdefault(str(question["factor_code"]), str(question["factor_name_ko"]))
        saved = [code for code in payload.get("learning_interests") or [] if code in names]
        st.subheader("더 배우고 싶은 역량")
        st.caption(f"이번 검사의 역량 중 더 배우고 싶은 것을 {LEARNING_INTEREST_LIMIT}개까지 고르세요(선택). "
                   "추천 과정을 고를 때 먼저 반영하고, 회사에는 역량별 인원만 집계해 전합니다.")
        interests = st.multiselect("더 배우고 싶은 역량", list(names), default=saved, format_func=names.get,
                                   max_selections=LEARNING_INTEREST_LIMIT, placeholder="고르지 않아도 제출할 수 있습니다",
                                   key=PREFIX + "learning_interests", label_visibility="collapsed")
        st.caption("최종 제출 후에는 응답을 변경할 수 없습니다.")
        if st.button("교육 전 검사 최종 제출", type="primary", key=PREFIX + "finish_pre", width="stretch"):
            payload["learning_interests"] = list(interests)
            if _save(store, token, assignment_id, phase, payload, True, codes):
                st.rerun()
        return
    st.caption("최종 제출 후에는 응답을 변경할 수 없습니다.")

    st.subheader("현업전이 환경 확인")
    st.caption("교육 내용을 업무에 적용할 수 있었는지 묻습니다. 이 응답은 역량점수에 합산하지 않고, 점수 변화를 해석하거나 후속조치를 정할 때만 씁니다.")
    stored = payload.get("post_transfer_responses", {})
    with st.form(PREFIX + "transfer_form"):
        values = {}
        with st.container(key=PREFIX + "transfer_scale"):
            for key, label in TRANSFER_ITEMS:
                value = stored.get(key)
                values[key] = st.radio(label, options=list(TRANSFER_LABELS), index=value - 1 if type(value) is int and 1 <= value <= 5 else None,
                                       format_func=lambda x: f"{x}. {TRANSFER_LABELS[x]}", horizontal=True, key=PREFIX + "transfer_" + key)
        st.markdown("**적용을 방해한 요인(복수 선택)**")
        saved_barriers = set(stored.get("barriers", []))
        with st.container(key=PREFIX + "barrier_checks"):
            barriers = [barrier for index, barrier in enumerate(BARRIERS)
                        if st.checkbox(barrier, value=barrier in saved_barriers, key=PREFIX + f"barrier_{index}")]
        applied = st.text_area("실제 업무에 적용한 교육 내용(선택)", value=str(stored.get("applied_content", "")), key=PREFIX + "applied", max_chars=2000)
        draft = st.form_submit_button("현업전이 응답 임시저장")
        finish = st.form_submit_button("교육 후 검사 최종 제출", type="primary", width="stretch")
    if not draft and not finish:
        return
    if "특별한 방해요인 없음" in barriers and len(barriers) > 1:
        st.error("'특별한 방해요인 없음'은 다른 방해요인과 함께 선택할 수 없습니다.")
        return
    if finish and any(v is None for v in values.values()):
        st.error("현업전이 항목 4개에 모두 응답해 주세요.")
        return
    payload["post_transfer_responses"] = {**{k: v for k, v in values.items() if v is not None}, "barriers": barriers, "applied_content": applied.strip()}
    if _save(store, token, assignment_id, phase, payload, bool(finish), codes):
        st.rerun()


def _render_question(store: Any, token: str, assignment_id: str, phase: str, questions: list[dict[str, Any]], payload: dict[str, Any]) -> None:
    responses = payload["responses"]
    codes = {q["question_code"] for q in questions}
    cursor_key = PREFIX + phase + "_cursor"
    cursor = max(0, min(int(st.session_state.get(cursor_key, payload["current_question"])), len(questions)))
    if cursor == len(questions) and set(responses) != codes:
        cursor = next(i for i, q in enumerate(questions) if q["question_code"] not in responses)
    st.session_state[cursor_key] = cursor
    if cursor == len(questions):
        payload["current_question"] = cursor
        _render_review(store, token, assignment_id, phase, questions, payload)
        return
    question = questions[cursor]
    code = question["question_code"]
    current = responses.get(code)
    st.progress(len(responses) / len(questions), text=f"{len(responses)}/{len(questions)}문항 저장됨")
    with st.container(border=True, key=PREFIX + "question_stage"):
        st.caption(f"{question['factor_name_ko']} · 문항 {cursor + 1}/{len(questions)} · 최근 8주")
        st.subheader(question["revised_text"])
        st.write("얼마나 자주 했습니까? 1~5 중에서 고르세요. 해당 행동을 할 상황이 없었다면 아래 '0. 수행 기회 없음'을 선택하세요. 선택하면 자동으로 저장되고 다음 문항으로 넘어갑니다.")
        # One click saves and advances; no separate save button.
        submit_args = (store, token, assignment_id, st.session_state[PREFIX + "owner"], phase, cursor, code, codes)
        response_key = PREFIX + f"{phase}_response_{code}"
        with st.container(key=PREFIX + "likert_scale"):
            st.radio("응답", options=list(LIKERT_OPTIONS), index=list(LIKERT_OPTIONS).index(current) if current in LIKERT_OPTIONS else None,
                     format_func=lambda x: f"{x}. {LIKERT_OPTIONS[x]}", horizontal=True, label_visibility="collapsed",
                     key=response_key, on_change=_submit_question, args=submit_args)
        with st.container(horizontal=True, horizontal_alignment="distribute", key=PREFIX + "question_nav"):
            st.button("← 이전 문항", disabled=cursor == 0, key=PREFIX + phase + "_previous", on_click=_go_to_question, args=(phase, cursor - 1))
            # Re-clicking the chosen option fires no change event; this retries a failed save or keeps an existing answer.
            st.button("제출 준비 →" if cursor == len(questions) - 1 else "다음 문항 →", key=PREFIX + phase + "_next",
                      disabled=st.session_state.get(response_key) is None, on_click=_submit_question, args=submit_args)


def render_participant(store: Any, token: str, principal: Mapping[str, Any]) -> None:
    """Render only this authenticated participant's assigned projects/results."""
    user_id = str(principal.get("id", ""))
    owner = hashlib.sha256(f"{token}|{user_id}".encode("utf-8")).hexdigest()
    _reset_scope(st.session_state, owner)
    # A verified commit receipt replaces only the read immediately following
    # that save. Pop before any early return; later reruns always reload the DB.
    saved_record = st.session_state.pop(PREFIX + "saved_record", None)
    try:
        assignments = store.list_assignments(token)
        if not isinstance(assignments, list) or any(not isinstance(a, Mapping) or str(a.get("user_id")) != user_id for a in assignments):
            raise ValueError("본인에게 배정된 프로젝트를 확인하지 못했습니다.")
        assignments = [a for a in assignments if a.get("active", True)]
    except Exception as exc:
        _reset_scope(st.session_state, owner, "")
        st.session_state[PREFIX + "focus"] = False
        _show_error("프로젝트를 불러오지 못했습니다.", exc)
        return
    if not assignments:
        _reset_scope(st.session_state, owner, "")
        st.info("아직 배정된 프로젝트가 없습니다. 교육담당자가 배정하면 이곳에 자동으로 표시됩니다.")
        return
    by_id = {str(a["id"]): a for a in assignments}
    selected = st.session_state.get(PREFIX + "assignment")
    if selected not in by_id:
        st.session_state[PREFIX + "focus"] = False
    focused = bool(st.session_state.get(PREFIX + "focus"))
    if not focused:
        st.title("나의 교육평가")
        st.caption(f"{principal.get('display_name') or principal.get('login_id') or '참여자'}님의 배정 프로젝트와 검사 결과입니다.")
    if focused:
        assignment_id = selected
    elif len(by_id) == 1:
        assignment_id = next(iter(by_id))
    else:
        selector = PREFIX + "selector"
        if st.session_state.get(selector) not in by_id:
            st.session_state.pop(selector, None)
        options = list(by_id)
        assignment_id = st.selectbox("참여할 프로젝트", options, index=options.index(selected) if selected in options else 0, format_func=lambda key: str(by_id[key]["project_name"]), key=selector)
    _reset_scope(st.session_state, owner, assignment_id)
    st.session_state.setdefault(PREFIX + "focus", False)
    assignment = by_id[assignment_id]
    config = assignment.get("config", {})
    try:
        if not isinstance(config, Mapping):
            raise ValueError("프로젝트 설정 형식이 올바르지 않습니다.")
        questions = _project_questions(config)
        codes = {q["question_code"] for q in questions}
    except Exception as exc:
        _show_error("검사를 불러오지 못했습니다.", exc)
        return
    # These flags come from this rerun's authorized assignment query. Read the
    # inactive phase's answers only when a completed comparison needs them.
    pre_complete = bool(assignment.get("pre_completed"))
    post_complete = bool(assignment.get("post_completed"))
    if not st.session_state.get(PREFIX + "focus"):
        with st.container(key=PREFIX + "project_card"):
            st.html(_journey_html(assignment, config, pre_complete, post_complete))
            if config.get("responses_purged_at"):
                st.info("교육 후 검사 마감일부터 1년이 지나 이 교육의 응답과 결과를 지웠습니다.")
                return
            if pre_complete and post_complete:
                st.button("나의 교육 전후 리포트 보기", key=PREFIX + "open_report", on_click=_choose_phase,
                          args=("post",), type="primary", width="stretch")
            before, after = st.columns(2)
            before.button("교육 전 검사", key=PREFIX + "enter_pre", on_click=_choose_phase, args=("pre",),
                          type="secondary" if pre_complete else "primary", width="stretch")
            after.button("교육 후 검사", key=PREFIX + "enter_post", on_click=_choose_phase, args=("post",),
                         type="primary" if pre_complete and not post_complete else "secondary", width="stretch")
        return
    phase = st.session_state.get(PREFIX + "phase", "pre")
    if phase not in PHASE_LABELS:
        phase = "pre"
        st.session_state[PREFIX + "phase"] = phase
    st.html('<span class="tap-assessment-focus" aria-hidden="true"></span>')
    st.button("내 교육으로 돌아가기", key=PREFIX + "exit_focus", on_click=_exit_focus)
    st.caption(f"{PHASE_LABELS[phase]} · {assignment['project_name']}")
    # A permanent block keeps form/question positions stable when a save error
    # or completion message appears. Per-question progress already confirms save.
    with st.container(key=PREFIX + "messages"):
        notice = st.session_state.pop(PREFIX + "notice", "")
        error = st.session_state.pop(PREFIX + "error", "")
        if notice:
            st.success(notice)
        if error:
            st.error(error)
    try:
        receipt = saved_record.get("record") if isinstance(saved_record, Mapping) and saved_record.get("owner") == owner else None
        if (isinstance(receipt, Mapping) and str(receipt.get("assignment_id")) == assignment_id
                and receipt.get("phase") == phase
                and receipt.get("completed") == (pre_complete if phase == "pre" else post_complete)):
            active_record = _checked_record(receipt, assignment_id, phase, codes)
        else:
            active_record = _checked_record(store.load_assessment(token, assignment_id, phase), assignment_id, phase, codes)
    except Exception as exc:
        _show_error("검사를 불러오지 못했습니다.", exc)
        return
    if active_record and active_record["completed"]:
        st.success(f"{PHASE_LABELS[phase]}가 최종 제출되었습니다. 제출된 응답은 변경할 수 없습니다.")
        if phase == "pre":
            _render_results(questions, config, active_record,
                            download=lambda: _render_pre_report_download(assignment, config, questions, active_record, principal))
        else:
            try:
                pre = _checked_record(store.load_assessment(token, assignment_id, "pre"), assignment_id, "pre", codes)
                if pre is None or not pre["completed"]:
                    raise ValueError("완료된 교육 전 검사 결과를 확인하지 못했습니다.")
            except Exception as exc:
                _show_error("비교 결과를 불러오지 못했습니다.", exc)
                return
            _render_results(questions, config, pre, active_record,
                            download=lambda: _render_report_download(assignment, config, questions, pre, active_record, principal))
        if phase == "pre" and not post_complete:
            st.button("교육 후 검사 열기", on_click=_choose_phase, args=("post",), key=PREFIX + "open_post", type="primary")
        return
    if phase == "post" and not pre_complete:
        st.info("교육 전 검사를 먼저 완료해 주세요. 교육 후에는 같은 계정의 교육 전 결과가 자동으로 연결됩니다.")
        st.button("교육 전 검사로 이동", on_click=_choose_phase, args=("pre",), key=PREFIX + "open_pre", type="primary")
        return
    try:
        start = date.fromisoformat(str(config.get(f"{phase}_start_date", "")))
        end = date.fromisoformat(str(config.get(f"{phase}_end_date", "")))
        if start > end:
            raise ValueError("검사 시작일이 종료일보다 늦습니다.")
    except ValueError:
        st.error("검사 기간이 올바르게 설정되지 않았습니다. 교육담당자에게 문의해 주세요.")
        return
    today = datetime.now(timezone(timedelta(hours=9))).date()
    if not start <= today <= end:
        st.info("아직 검사 기간이 시작되지 않았습니다." if today < start else "검사 기간이 종료되었습니다. 교육담당자에게 문의해 주세요.")
        return
    from tap.account_consent import has_consent, render_consent
    if not has_consent(principal):
        # Nothing is stored before this agreement; the store refuses answers without it as well.
        render_consent(store, token)
        return
    st.caption("최근 8주 동안 실제 업무에서 나타난 행동을 기준으로 응답해 주세요.")
    st.caption(PRIVACY_NOTICE)
    _render_question(store, token, assignment_id, phase, questions, _current_payload(active_record, phase))
