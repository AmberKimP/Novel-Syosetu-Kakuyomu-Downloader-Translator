import logging
import re
import traceback
from datetime import datetime
from typing import Dict, Any, Optional, List
from collections.abc import Callable

from ai import AiRoute, AiTarget
from ai.models.playground import PlaygroundModel
from system.data import load_data
from find.site import KakuyomuSearch, NaroSearch, SyosetuSearch
from .ai_client import SuggestionAIClient
from .executor import SearchExecutor
from .agent import SearchAgent
from .ranker import CandidateRanker
from system import events
from .utils import PrintIo, RecommendationCancelled, check_cancelled, normalize_url

_rlog = logging.getLogger("app.recommend")
_TAG_RE = re.compile(r"<[^>]+>")


def _file_logged(log: Optional[Callable]) -> Callable:
    """화면 로그 콜백을 감싸 같은 내용을 앱 로그(app.recommend)에도 남긴다. 화면에만 보이면 나중에 원인을 알 수 없다."""
    def wrapped(log_type, text, *args, **kwargs):
        plain = _TAG_RE.sub("", str(text)).replace("\n", " ").strip()
        _rlog.info("[%s] %s", log_type, plain[:600])
        if log:
            log(log_type, text, *args, **kwargs)
    return wrapped


def _load_excluded():
    """추천 제외 목록: (정규화한 주소들, 공백 뺀 소문자 제목들, 원래 제목들)."""
    excluded_dict = load_data().get("recommend_excluded", {})
    excluded_urls = set()
    excluded_titles = set()
    excluded_titles_raw: List[str] = []

    for k, info in excluded_dict.items():
        if k.startswith("http"):
            excluded_urls.add(normalize_url(k))
        if isinstance(info, dict):
            u = info.get("url")
            if u:
                excluded_urls.add(normalize_url(u))
            for t_field in ["title", "title_ko"]:
                t_val = info.get(t_field)
                if t_val and str(t_val).strip():
                    excluded_titles.add(str(t_val).strip().lower().replace(" ", ""))
                    excluded_titles_raw.append(str(t_val).strip())
        elif isinstance(info, str) and info.strip():
            excluded_titles.add(info.strip().lower().replace(" ", ""))
            excluded_titles_raw.append(info.strip())
    return excluded_urls, excluded_titles, excluded_titles_raw


def _note_degraded(result: Dict[str, Any], steps: List[str]) -> Dict[str, Any]:
    """AI 없이 대신 처리한 단계가 있으면 결과 총평 맨 앞에 알린다."""
    result["degraded_steps"] = list(steps)
    if steps and result.get("recommended_works"):
        warn = f"※ AI 서버 혼잡 등으로 {', '.join(steps)} 단계를 AI 없이 처리해 추천이 덜 정확할 수 있습니다."
        note = str(result.get("curator_note", "") or "").strip()
        result["curator_note"] = f"{warn}\n\n{note}" if note else warn
    return result


def _without_shown(candidates: List[Dict[str, Any]], works: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """후보 중 이번에 보여 준 작품을 뺀 나머지 (사전 검토 점수 높은 순)."""
    shown = {normalize_url(w.get("url", "")) for w in works if isinstance(w, dict)}
    rest = [c for c in candidates if normalize_url(c.get("url", "")) not in shown]
    return sorted(rest, key=lambda x: int(x.get("triage_score", 0) or 0), reverse=True)


class NovelRecommender:
    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        user_data: dict = {"list": {"없음": {"src": "None"}}},
        log: Callable = None,
        ai_target: Optional[int] = None,
        ai_route: Optional[AiRoute] = None,
        conversation_history: Optional[List[Dict[str, str]]] = None,
        check: Optional[Callable[[], bool]] = None,
        session_id: Optional[str] = None
    ):
        chosen_model = model or AiRoute.DEFAULT_MODEL
        chosen_target = ai_target if ai_target is not None else AiRoute.detect_target(chosen_model)

        self.log = _file_logged(log)
        self.check = check or (lambda: False)
        self.ai = SuggestionAIClient(
            api_key=api_key,
            model=chosen_model,
            ai_target=chosen_target,
            ai_route=ai_route,
            log_callback=self.log,
            check_callback=self.check,
            session_id=session_id
        )
        self.executor = SearchExecutor(check_callback=self.check)
        self.user_data = user_data if user_data != {'list': {}} else {"list": {"없음": {"src": "None"}}}
        self.conversation_history: List[Dict[str, str]] = list(conversation_history) if conversation_history else []

        self.site_meta = {
            'kakuyomu': {'cls': KakuyomuSearch, 'name': '카쿠요무'},
            'naro': {'cls': NaroSearch, 'name': '소설가가 되자'},
            'hameln': {'cls': SyosetuSearch, 'name': '하멜른'}
        }
        self.site_success_counts = {'kakuyomu': 0, 'naro': 0, 'hameln': 0}

        self.agent = SearchAgent(
            ai_client=self.ai,
            executor=self.executor,
            site_meta=self.site_meta,
            site_success_counts=self.site_success_counts,
            log_callback=self.log,
            check_callback=self.check
        )
        self.ranker = CandidateRanker(ai_client=self.ai, check_callback=self.check)

    def _apply_check_callback(self, active_check: Callable[[], bool]):
        self.ai.check = active_check
        self.executor.check = active_check
        self.agent.check = active_check
        self.ranker.check = active_check

    def _check_cancelled(self, active_check: Callable[[], bool]):
        check_cancelled(active_check)

    def _extract_error_code(self, e: Exception) -> str:
        for attr in ("code", "status_code", "status"):
            val = getattr(e, attr, None)
            if val is not None and str(val).strip():
                return str(val).strip()
        msg = str(e)
        m = re.search(
            r'\b([45]\d{2}|RESOURCE_EXHAUSTED|UNAVAILABLE|INVALID_ARGUMENT|PERMISSION_DENIED|UNAUTHENTICATED|DEADLINE_EXCEEDED|NOT_FOUND)\b',
            msg
        )
        if m:
            return m.group(1)
        return type(e).__name__

    def get_read_history(self, check_callback: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        active_check = check_callback if check_callback is not None else self.check
        self._check_cancelled(active_check)

        self.log("info", "사용자 감상 이력 데이터베이스 로드 중...")
        PrintIo("[행동] 사용자 감상 목록 로드")
        user_data = self.user_data

        raw_list = user_data.get("list", {})
        history_items = []
        read_urls = set()

        for title, info in raw_list.items():
            self._check_cancelled(active_check)
            if not isinstance(info, dict):
                continue
            src = info.get("src", "")
            norm_url = normalize_url(src)
            if norm_url:
                read_urls.add(norm_url)

            site_key = "unknown"
            if "kakuyomu.jp" in src:
                site_key = "kakuyomu"
            elif "syosetu.org" in src:
                site_key = "hameln"
            elif "syosetu.com" in src:
                site_key = "naro"

            set_data = {
                "title": title,
                "url": src
            }
            try:
                site_cls = {"kakuyomu": KakuyomuSearch, "naro": NaroSearch, "hameln": SyosetuSearch}[site_key]
                set_data["story"], set_data["keywords"] = self.executor.get_description(site_key, site_cls, src)
                self._check_cancelled(active_check)
            except RecommendationCancelled:
                raise
            except Exception:
                self._check_cancelled(active_check)

            history_items.append(set_data)

        return {"items": history_items, "read_urls": read_urls}

    def _run_recommendation_body(
        self,
        top_k: int = 5,
        user_custom_prompt: Optional[str] = None,
        previous_history: Optional[List[Dict[str, str]]] = None,
        check: Optional[Callable[[], bool]] = None
    ) -> Dict[str, Any]:
        start_time = datetime.now()
        PrintIo("=== 신규 파이프라인 가동 ===")
        _rlog.info(
            "추천 시작: [%s] 모델 %s, 상위 %s, 감상 목록 %s개, 요청 조건 %s자",
            self.ai.target_name, self.ai.model, top_k,
            len(self.user_data.get("list", {})), len(user_custom_prompt or ""),
        )
        active_check = check if check is not None else self.check
        self._apply_check_callback(active_check)
        self.ai.degraded_steps = []

        try:
            self._check_cancelled(active_check)

            self.site_success_counts['kakuyomu'] = 0
            self.site_success_counts['naro'] = 0
            self.site_success_counts['hameln'] = 0

            history = self.get_read_history(check_callback=active_check)
            self._check_cancelled(active_check)
            history_items = history["items"]
            read_urls = history["read_urls"]

            if not history_items:
                msg = "읽은 작품 기록이 없습니다."
                _rlog.warning("추천 실패: %s", msg)
                return {"error": msg, "recommended_works": []}

            excluded_urls, excluded_titles, excluded_titles_raw = _load_excluded()

            seed_history = previous_history if previous_history is not None else self.conversation_history

            candidates, history_analysis, main_request, user_profile, conv_history = self.agent.run_search_loop(
                history_items=history_items,
                read_urls=read_urls,
                user_custom_prompt=user_custom_prompt,
                top_k=top_k,
                excluded_urls=excluded_urls,
                excluded_titles=excluded_titles,
                excluded_titles_raw=excluded_titles_raw,
                initial_conversation_history=seed_history,
                check_callback=active_check
            )
            self._check_cancelled(active_check)

            if not candidates and self.ai.last_error:
                # AI 호출이 실패해 검색 전략을 못 받은 경우: '후보작 없음' 이 아니라 실패로 알린다
                msg = f'AI 호출 실패 ("{self.ai.last_error}") 로 작품을 찾지 못했습니다. 잠시 후 다시 시도하세요.'
                _rlog.warning("추천 실패: %s", msg)
                return {"error": msg, "recommended_works": []}

            all_excluded_for_ranker: List[str] = []
            seen_ex = set()
            for h in history_items:
                t = str(h.get("title", "")).strip()
                if t and t != "없음" and t not in seen_ex:
                    seen_ex.add(t)
                    all_excluded_for_ranker.append(t)
            for t in excluded_titles_raw:
                if t and t != "없음" and t not in seen_ex:
                    seen_ex.add(t)
                    all_excluded_for_ranker.append(t)

            PrintIo(f"\n[최종 탐색 결산] 총 {len(candidates)}개 후보 확보")
            self.log(
                "info",
                f"누적 {len(candidates)}작품 중 상위 {top_k}작품 선별 진행..."
            )

            self._check_cancelled(active_check)

            final_result = self.ranker.rerank_and_synthesize(
                history_analysis=history_analysis,
                main_request=main_request,
                candidates=candidates,
                top_k=top_k,
                user_profile=user_profile,
                conversation_history=conv_history,
                known_excluded_titles=all_excluded_for_ranker,
                check_callback=active_check
            )
            self._check_cancelled(active_check)

            rec_titles = [
                f"{w.get('title_ja', '')}"
                for w in final_result.get("recommended_works", [])
                if isinstance(w, dict)
            ]
            conv_history.append({
                "stage": "최종 추천 완료",
                "content": f"총평: {final_result.get('curator_note', '')} | 선별 작품: {', '.join(rec_titles) if rec_titles else '없음'}"
            })
            self.conversation_history = conv_history

            final_result["user_custom_prompt"] = user_custom_prompt
            final_result["main_request"] = main_request
            final_result["user_profile"] = user_profile
            final_result["conversation_history"] = conv_history
            # '더 보기' 용: 새로 검색하지 않고 이번에 모은 후보 중 안 보여 준 작품으로 다음 순위를 고른다
            final_result["more_context"] = {
                "history_analysis": history_analysis,
                "main_request": main_request,
                "user_profile": user_profile,
                "conversation_history": conv_history,
                "known_excluded_titles": all_excluded_for_ranker,
                "remaining": _without_shown(candidates, final_result.get("recommended_works", [])),
            }

            duration = (datetime.now() - start_time).total_seconds()
            PrintIo(f"=== 추천 파이프라인 완료 ({duration:.2f}초 소요) ===")
            _rlog.info(
                "추천 완료: 후보 %s작품 중 %s작품 선별 (%.0f초)%s",
                len(candidates), len(final_result.get("recommended_works", [])), duration,
                f", AI 없이 처리한 단계: {', '.join(self.ai.degraded_steps)}" if self.ai.degraded_steps else "",
            )
            return _note_degraded(final_result, self.ai.degraded_steps)

        except RecommendationCancelled:
            self.log("info", "추천 작업이 중단되었습니다.")
            PrintIo("=== 추천 작업 중단 ===")
            return {"cancelled": True, "recommended_works": []}
        except Exception as e:
            err_code = self._extract_error_code(e)
            self.log("info", f'AI 호출 에러 "{err_code}"')
            PrintIo(f"[치명적 오류]: {e}\n{traceback.format_exc()}")
            _rlog.error("추천 중 오류", exc_info=True)
            return {"error": str(e), "recommended_works": []}
        finally:
            if self.ai.ai_target == int(AiTarget.PLAYGROUND):
                try:
                    PlaygroundModel.close_session(self.ai.session_id)
                except Exception:
                    pass

    def run_recommendation(self, top_k: int = 5, user_custom_prompt: Optional[str] = None,
                           previous_history: Optional[List[Dict[str, str]]] = None,
                           check: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        with events.bind(task="recommend", sid=self.ai.session_id), events.job(
                "recommend.job", model=self.ai.model, target=self.ai.ai_target, top_k=top_k,
                history=len(self.user_data.get("list", {})), prompt_chars=len(user_custom_prompt or "")) as sp:
            result = self._run_recommendation_body(top_k, user_custom_prompt, previous_history, check)
            _job_result(sp, result, self.ai.degraded_steps)
            return result

    def run_more(self, more_context: Dict[str, Any], top_k: int = 5,
                 check: Optional[Callable[[], bool]] = None) -> Dict[str, Any]:
        with events.bind(task="recommend", sid=self.ai.session_id), events.job(
                "recommend.more", model=self.ai.model, top_k=top_k,
                remaining=len((more_context or {}).get("remaining") or [])) as sp:
            result = self._run_more_body(more_context, top_k, check)
            _job_result(sp, result, self.ai.degraded_steps)
            return result

    def _run_more_body(
        self,
        more_context: Dict[str, Any],
        top_k: int = 5,
        check: Optional[Callable[[], bool]] = None
    ) -> Dict[str, Any]:
        """앞선 추천에서 남은 후보 중 다음 순위 top_k 작품을 고른다 (사이트 검색 없이 AI 순위 매기기 한 번)."""
        active_check = check if check is not None else self.check
        self._apply_check_callback(active_check)
        ctx = dict(more_context or {})
        self.ai.degraded_steps = []
        try:
            self._check_cancelled(active_check)
            excluded_urls, excluded_titles, _ = _load_excluded()
            remaining = [
                c for c in ctx.get("remaining", [])
                if normalize_url(c.get("url", "")) not in excluded_urls
                and str(c.get("title", "")).strip().lower().replace(" ", "") not in excluded_titles
            ]
            _rlog.info("추가 추천 시작: [%s] 모델 %s, 남은 후보 %s작품 중 %s작품", self.ai.target_name, self.ai.model, len(remaining), top_k)
            if not remaining:
                ctx["remaining"] = []
                return {"curator_note": "", "recommended_works": [], "more_context": ctx}

            self.log("info", f"남은 후보 {len(remaining)}작품 중 다음 {top_k}작품 선별 진행...")
            result = self.ranker.rerank_and_synthesize(
                history_analysis=ctx.get("history_analysis", []),
                main_request=ctx.get("main_request", {}),
                candidates=remaining,
                top_k=top_k,
                user_profile=ctx.get("user_profile"),
                conversation_history=ctx.get("conversation_history"),
                known_excluded_titles=ctx.get("known_excluded_titles"),
                check_callback=active_check
            )
            self._check_cancelled(active_check)
            works = result.get("recommended_works", [])
            ctx["remaining"] = _without_shown(remaining, works)
            result["more_context"] = ctx
            _rlog.info("추가 추천 완료: %s작품, 남은 후보 %s작품", len(works), len(ctx["remaining"]))
            return _note_degraded(result, self.ai.degraded_steps)
        except RecommendationCancelled:
            self.log("info", "추천 작업이 중단되었습니다.")
            return {"cancelled": True, "recommended_works": []}
        except Exception as e:
            self.log("info", f'AI 호출 에러 "{self._extract_error_code(e)}"')
            _rlog.error("추가 추천 중 오류", exc_info=True)
            return {"error": str(e), "recommended_works": []}
        finally:
            if self.ai.ai_target == int(AiTarget.PLAYGROUND):
                try:
                    PlaygroundModel.close_session(self.ai.session_id)
                except Exception:
                    pass


def _job_result(sp, result, degraded):
    """추천 작업 결과를 이벤트 로그의 job.end 줄에 붙인다."""
    result = result or {}
    sp["works"] = len(result.get("recommended_works") or [])
    sp["cancelled"] = bool(result.get("cancelled")) or None
    sp["error"] = (str(result["error"])[:200] if result.get("error") else None)
    sp["degraded"] = list(degraded) if degraded else None
