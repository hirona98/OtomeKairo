from __future__ import annotations

from typing import Any

from otomekairo.llm.contracts import (
    validate_memory_interpretation_contract,
    validate_memory_reflection_summary_contract,
)


class LLMMockMemoryMixin:
    def generate_memory_interpretation(
        self,
        model_config: dict,
        input_text: str,
        recall_hint: dict,
        decision: dict,
        speech_text: str | None,
        memory_context: dict[str, Any] | None = None,
        *,
        persona_context: Any,
        correction_targets: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # model確認
        self._assert_mock_model(model_config)
        _ = persona_context
        person_ref, person_display_name = self._mock_memory_context_person(memory_context)

        # Episode要約
        normalized = input_text.strip()
        episode = {
            "episode_type": self._mock_episode_type(recall_hint["primary_recall_focus"]),
            "episode_series_id": None,
            "primary_scope_type": self._mock_primary_scope_type(
                recall_hint["primary_recall_focus"],
                person_ref=person_ref,
            ),
            "primary_scope_key": self._mock_primary_scope_key(
                recall_hint["primary_recall_focus"],
                person_ref=person_ref,
            ),
            "summary_text": normalized or "空の入力だった。",
            "outcome_text": speech_text or decision["reason_summary"],
            "open_loops": self._mock_open_loops(normalized, recall_hint["primary_recall_focus"]),
            "salience": 0.72 if normalized else 0.2,
        }

        # 候補memory unit群と既存約束の状態遷移
        active_commitments = (memory_context or {}).get("active_commitments") or []
        evidence_sources = (memory_context or {}).get("evidence_sources") or []
        input_ref = next(item["ref"] for item in evidence_sources if "input" in item["usage_roles"])
        candidate_memory_units, commitment_updates = self._mock_memory_candidates_and_commitments(
            normalized,
            person_ref=person_ref,
            person_display_name=person_display_name,
            active_commitments=active_commitments,
            input_ref=input_ref,
        )
        for candidate in candidate_memory_units:
            source = candidate["qualifiers_hint"].pop("source", "inference")
            candidate["grounding"] = {
                "evidence_refs": [input_ref],
                "support_kind": {"explicit_statement": "person_statement", "explicit_correction": "person_correction",
                                 "explicit_confirmation": "person_confirmation"}.get(source, "inference"),
                "retention": "long_term", "retention_reason": "モックで継続理解として設定された候補。",
            }

        # episode affect生成
        episode_affects = self._mock_episode_affects(normalized, person_ref=person_ref)

        # payload作成
        payload = {
            "episode": episode,
            "candidate_memory_units": candidate_memory_units,
            "commitment_updates": commitment_updates,
            "episode_affects": episode_affects,
            "interest_updates": {"create": [], "update": [], "end": []},
        }
        if correction_targets:
            payload["correction_status"] = "no_correction"
            payload["selected_targets"] = []
        validate_memory_interpretation_contract(payload)
        if not correction_targets:
            payload["correction_status"] = "no_correction"
            payload["selected_targets"] = []
        return payload

    def generate_memory_reflection_summary(
        self,
        model_config: dict,
        source_pack: dict[str, Any],
    ) -> dict[str, Any]:
        # model確認
        self._assert_mock_model(model_config)

        scopes = source_pack.get("scopes")
        if not isinstance(scopes, list) or not scopes:
            scopes = [source_pack]

        summaries: list[dict[str, str]] = []
        for index, evidence_pack in enumerate(scopes):
            if not isinstance(evidence_pack, dict):
                continue
            scope_ref = evidence_pack.get("scope_ref")
            if not isinstance(scope_ref, str) or not scope_ref.startswith("scope:"):
                scope_ref = f"scope:{index}"
            scope_type = str(evidence_pack.get("scope_type") or "")
            scope_key = str(evidence_pack.get("scope_key") or "")
            scope_label = str(evidence_pack.get("scope_label") or scope_key).strip()
            counts = evidence_pack.get("evidence_counts", {})
            open_loop_count = counts.get("open_loops", 0) if isinstance(counts, dict) else 0
            summary_status = str(evidence_pack.get("summary_status_candidate") or "inferred")
            mood_state = evidence_pack.get("mood_state")
            affect_state = evidence_pack.get("affect_state")
            theme = self._mock_reflection_theme(
                evidence_pack.get("memory_units"),
                mood_state=mood_state,
                affect_state=affect_state,
            )

            if scope_type == "topic":
                topic_label = self._mock_reflection_scope_label(scope_key)
                if int(open_loop_count) > 0:
                    summary_text = f"最近は {topic_label} に関する話題が未完了の流れを含みながら続いている。"
                else:
                    summary_text = f"最近は {topic_label} に関する話題が繰り返し現れている。"
            elif scope_type == "relationship":
                relation_label = f"{self._mock_reflection_scope_label(scope_key)} の関係文脈"
                if int(open_loop_count) > 0:
                    summary_text = f"最近の{relation_label}では、{theme}がありつつ、続きを確かめる流れが続いている。"
                elif summary_status == "confirmed":
                    summary_text = f"最近の{relation_label}では、{theme}が少しずつ安定している。"
                else:
                    summary_text = f"最近の{relation_label}では、{theme}がゆるやかに積み上がっている。"
            elif scope_type == "self":
                if int(open_loop_count) > 0:
                    summary_text = f"最近の自分側の応答では、{theme}があり、継続中の確認事項も抱えている。"
                else:
                    summary_text = f"最近の自分側の応答では、{theme}が続いている。"
            else:
                summary_text = f"最近の{scope_label}に関するやり取りでは、{theme}の理解が少しずつ積み上がっている。"

            summaries.append(
                {
                    "scope_ref": scope_ref,
                    "summary_text": summary_text[:140].replace("\n", " ").strip(),
                }
            )

        payload = {"summaries": summaries}
        validate_memory_reflection_summary_contract(payload)
        return payload

    def review_memory_reflection_summaries(self, model_config: dict, source_pack: dict[str, Any]) -> dict[str, Any]:
        self._assert_mock_model(model_config)
        return {"reviews": [
            {"scope_ref": item["scope_ref"], "supported": True, "scope_supported": True, "memory_worthy": True, "reason_summary": "モック照合で対象を確認した。"}
            for item in source_pack["summary_candidates"]
        ]}

    def generate_memory_reflection_self_profile(
        self, model_config: dict, source_pack: dict[str, Any],
    ) -> dict[str, Any]:
        self._assert_mock_model(model_config)
        return {"updates": []}

    def review_memory_reflection_self_profile(
        self, model_config: dict, source_pack: dict[str, Any],
    ) -> dict[str, Any]:
        self._assert_mock_model(model_config)
        return {
            "reviews": [
                {
                    "candidate_ref": item["candidate_ref"],
                    "reason_summary": "モック照合で根拠と人格枠内整合を確認した。",
                    "evidence_supported": True,
                    "within_persona_bounds": True,
                    "beyond_persona_restatement": True,
                    "durable_and_distinct": True,
                }
                for item in source_pack.get("candidates", [])
            ]
        }

    def _mock_episode_type(self, primary_recall_focus: str) -> str:
        # マッピング
        if primary_recall_focus in {"person", "state"}:
            return "consultation"
        if primary_recall_focus == "commitment":
            return "commitment_followup"
        if primary_recall_focus == "preference":
            return "preference_talk"
        if primary_recall_focus == "relationship":
            return "relationship_check"
        return "conversation"

    def _mock_primary_scope_type(self, primary_recall_focus: str, *, person_ref: str | None) -> str:
        # マッピング
        if person_ref is None:
            return "self"
        if primary_recall_focus in {"commitment", "relationship"}:
            return "relationship"
        return "entity"

    def _mock_primary_scope_key(self, primary_recall_focus: str, *, person_ref: str | None) -> str:
        # マッピング
        if person_ref is None:
            return "self"
        if primary_recall_focus in {"commitment", "relationship"}:
            return f"self|{person_ref}"
        return person_ref

    def _mock_open_loops(self, normalized: str, primary_recall_focus: str) -> list[str]:
        # ループルール
        if primary_recall_focus in {"person", "commitment", "episodic"} and normalized:
            return [normalized[:80]]
        return []

    def _mock_candidate_memory_units(
        self,
        normalized: str,
        *,
        person_ref: str | None,
        person_display_name: str | None,
    ) -> list[dict[str, Any]]:
        # 空
        if not normalized or person_ref is None or person_display_name is None:
            return []

        # 構築群
        candidates: list[dict[str, Any]] = []
        correction_signal = self._mock_has_correction_signal(normalized)

        # 事実
        fact_candidate = self._mock_fact_candidate(
            normalized,
            correction_signal=correction_signal,
            person_ref=person_ref,
            person_display_name=person_display_name,
        )
        if fact_candidate is not None:
            candidates.append(fact_candidate)

        preference_dormant_request = (
            "辛" in normalized
            and any(token in normalized for token in ("扱わない", "出さない", "触れない", "忘れて"))
        )
        if any(token in normalized for token in ("好き", "食べたい", "嫌い", "苦手")) or preference_dormant_request:
            candidates.append(
                {
                    "memory_type": "preference",
                    "scope_type": "entity",
                    "scope_key": person_ref,
                    "subject_ref": person_ref,
                    "predicate": "likes",
                    "object_ref_or_value": self._mock_preference_object(normalized),
                    "summary_text": self._mock_preference_summary(
                        normalized,
                        person_display_name=person_display_name,
                    ),
                    "status": "dormant" if preference_dormant_request else "confirmed",
                    "commitment_state": None,
                    "confidence": 0.86,
                    "salience": 0.78,
                    "valid_from": None,
                    "valid_to": None,
                    "qualifiers": {
                        "polarity": self._mock_preference_polarity(normalized),
                        "source": "explicit_correction" if correction_signal else "explicit_statement",
                        "negates_previous": correction_signal,
                        "dormant": preference_dormant_request,
                    },
                    "reason": "発話中に好みや苦手の明示が含まれており、必要なら既存理解の訂正にもなりうるため。",
                }
            )

        if any(token in normalized for token in ("約束", "今度", "また話", "また今度", "後で")):
            commitment_state = "open"
            commitment_summary = f"自分と{person_display_name}が後で続きを話す流れが残っている。"
            if any(token in normalized for token in ("完了", "終わり", "済んだ")):
                commitment_state = "done"
                commitment_summary = f"自分と{person_display_name}が後で続きを話す流れは完了している。"
            elif any(token in normalized for token in ("キャンセル", "取り消し", "やめる")):
                commitment_state = "cancelled"
                commitment_summary = f"自分と{person_display_name}が後で続きを話す流れは取り消されている。"
            elif any(token in normalized for token in ("保留", "待って")):
                commitment_state = "on_hold"
                commitment_summary = f"自分と{person_display_name}が後で続きを話す流れは保留されている。"
            elif "確認待ち" in normalized:
                commitment_state = "waiting_confirmation"
                commitment_summary = f"自分と{person_display_name}が後で続きを話す流れは確認待ちで残っている。"
            candidates.append(
                {
                    "memory_type": "commitment",
                    "scope_type": "relationship",
                    "scope_key": f"self|{person_ref}",
                    "subject_ref": "self",
                    "predicate": "talk_again",
                    "object_ref_or_value": "topic:conversation",
                    "summary_text": commitment_summary,
                    "status": "inferred",
                    "commitment_state": commitment_state,
                    "confidence": 0.74,
                    "salience": 0.88,
                    "valid_from": None,
                    "valid_to": None,
                    "qualifiers": {
                        "commitment_actor": "mutual",
                        "source": "inference",
                    },
                    "reason": "後続会話や約束を示す表現が含まれていたため。",
                }
            )

        if any(token in normalized for token in ("眠れて", "疲れ", "しんど", "つらい")):
            candidates.append(
                {
                    "memory_type": "interpretation",
                    "scope_type": "entity",
                    "scope_key": person_ref,
                    "subject_ref": person_ref,
                    "predicate": "seems",
                    "object_ref_or_value": "state:tired",
                    "summary_text": f"{person_display_name}は最近疲れや睡眠の問題を抱えていそうだ。",
                    "status": "inferred",
                    "commitment_state": None,
                    "confidence": 0.62,
                    "salience": 0.8,
                    "valid_from": None,
                    "valid_to": None,
                    "qualifiers": {
                        "domain": "health",
                        "source": "inference",
                    },
                    "reason": "体調や睡眠に関する示唆があったため。",
                }
            )

        return [self._mock_candidate_memo(candidate) for candidate in candidates]

    def _mock_memory_candidates_and_commitments(
        self,
        normalized: str,
        *,
        person_ref: str,
        person_display_name: str,
        active_commitments: list[dict[str, Any]],
        input_ref: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        candidates = self._mock_candidate_memory_units(
            normalized,
            person_ref=person_ref,
            person_display_name=person_display_name,
        )
        commitment_updates: list[dict[str, Any]] = []
        remaining_candidates: list[dict[str, Any]] = []
        for candidate in candidates:
            if candidate["memory_type"] != "commitment":
                remaining_candidates.append(candidate)
                continue
            target_state = candidate["qualifiers_hint"].get("commitment_state") or "open"
            matching = next(
                (item for item in active_commitments if item.get("scope_key") == candidate["subject_hint"]),
                active_commitments[0] if active_commitments else None,
            )
            if matching is not None:
                if target_state != matching.get("commitment_state"):
                    commitment_updates.append({
                        "memory_unit_id": matching["memory_unit_id"],
                        "evidence_refs": [input_ref],
                        "reason_summary": "モック入力で約束の履行状態変化が示された。",
                        "commitment_state": target_state,
                        "summary_text": candidate["summary_text"],
                    })
                continue
            if target_state not in {"done", "cancelled"}:
                remaining_candidates.append(candidate)
        return remaining_candidates, commitment_updates

    def _mock_candidate_memo(self, candidate: dict[str, Any]) -> dict[str, Any]:
        # mock 内部候補を memory_interpretation の候補メモ契約へ落とす。
        qualifiers = dict(candidate.get("qualifiers", {}))
        if candidate.get("commitment_state") is not None:
            qualifiers["commitment_state"] = candidate["commitment_state"]
        subject_hint = candidate.get("subject_ref")
        if candidate.get("scope_type") == "relationship":
            subject_hint = candidate.get("scope_key")
        return {
            "memory_type": candidate["memory_type"],
            "scope": candidate["scope_type"],
            "subject_hint": subject_hint,
            "predicate_hint": candidate["predicate"],
            "object_hint": ({
                "kind": "reference" if candidate["memory_type"] == "relation" else "value",
                "value": candidate["object_ref_or_value"],
            } if candidate.get("object_ref_or_value") is not None else None),
            "qualifiers_hint": qualifiers,
            "summary_text": candidate["summary_text"],
            "evidence_text": candidate["reason"],
            "confidence_hint": self._mock_confidence_hint(candidate["confidence"]),
        }

    def _mock_confidence_hint(self, confidence: Any) -> str:
        if isinstance(confidence, (int, float)) and confidence >= 0.8:
            return "high"
        if isinstance(confidence, (int, float)) and confidence >= 0.55:
            return "medium"
        return "low"

    def _mock_fact_candidate(
        self,
        normalized: str,
        *,
        correction_signal: bool,
        person_ref: str,
        person_display_name: str,
    ) -> dict[str, Any] | None:
        # 日次リズム
        if "朝型" in normalized or "夜型" in normalized:
            object_ref = "rhythm:morning" if "朝型" in normalized else "rhythm:night"
            summary_text = (
                f"{person_display_name}の生活リズムは朝型寄りだ。"
                if "朝型" in normalized
                else f"{person_display_name}の生活リズムは夜型寄りだ。"
            )
            reason = "生活リズムに関する明示があり、継続理解として残す価値があるため。"
            if correction_signal:
                reason = "生活リズムに関する明示訂正があり、既存理解の更新候補になるため。"
            return {
                "memory_type": "fact",
                "scope_type": "entity",
                "scope_key": person_ref,
                "subject_ref": person_ref,
                "predicate": "daily_rhythm",
                "object_ref_or_value": object_ref,
                "summary_text": summary_text,
                "status": "confirmed",
                "commitment_state": None,
                "confidence": 0.9,
                "salience": 0.76,
                "valid_from": None,
                "valid_to": None,
                "qualifiers": {
                    "source": "explicit_correction" if correction_signal else "explicit_statement",
                    "negates_previous": correction_signal,
                    "temporal_scope": "current",
                },
                "reason": reason,
            }

        # 作業スタイル
        if any(token in normalized for token in ("在宅", "リモート", "出社")):
            object_ref = "work:remote" if "在宅" in normalized or "リモート" in normalized else "work:office"
            summary_text = (
                f"{person_display_name}の働き方は在宅寄りだ。"
                if object_ref == "work:remote"
                else f"{person_display_name}の働き方は出社寄りだ。"
            )
            reason = "働き方に関する明示があり、継続理解として残す価値があるため。"
            if correction_signal:
                reason = "働き方に関する明示訂正があり、既存理解の更新候補になるため。"
            return {
                "memory_type": "fact",
                "scope_type": "entity",
                "scope_key": person_ref,
                "subject_ref": person_ref,
                "predicate": "work_style",
                "object_ref_or_value": object_ref,
                "summary_text": summary_text,
                "status": "confirmed",
                "commitment_state": None,
                "confidence": 0.88,
                "salience": 0.72,
                "valid_from": None,
                "valid_to": None,
                "qualifiers": {
                    "source": "explicit_correction" if correction_signal else "explicit_statement",
                    "negates_previous": correction_signal,
                    "temporal_scope": "current",
                },
                "reason": reason,
            }

        # 結果
        return None

    def _mock_has_correction_signal(self, normalized: str) -> bool:
        # mock でも訂正検出を語彙一致には寄せない。
        _ = normalized
        return False

    def _mock_preference_object(self, normalized: str) -> str:
        # マッピング
        if "辛" in normalized:
            return "food:spicy"
        if "甘" in normalized:
            return "food:sweet"
        if "食べ" in normalized:
            return "topic:food"
        return "preference:stated"

    def _mock_preference_summary(self, normalized: str, *, person_display_name: str) -> str:
        # マッピング
        if "嫌い" in normalized or "苦手" in normalized:
            return f"{person_display_name}には苦手な好みがある。"
        return f"{person_display_name}にははっきりした好みがある。"

    def _mock_preference_polarity(self, normalized: str) -> str:
        # マッピング
        if "嫌い" in normalized or "苦手" in normalized:
            return "negative"
        return "positive"

    def _mock_episode_affects(
        self,
        normalized: str,
        *,
        person_ref: str | None,
    ) -> list[dict[str, Any]]:
        # 構築群
        updates: list[dict[str, Any]] = []
        if any(token in normalized for token in ("疲れ", "しんど", "つらい", "不安")):
            updates.append(
                {
                    "target_scope_type": "self",
                    "target_scope_key": "self",
                    "affect_label": "concern",
                    "vad": {"v": -0.34, "a": 0.42, "d": -0.18},
                    "intensity": 0.72,
                    "confidence": 0.82,
                    "summary_text": "相手のしんどさに反応して少し気が張った。",
                }
            )
            if person_ref is not None:
                updates.append(
                    {
                        "target_scope_type": "relationship",
                        "target_scope_key": f"self|{person_ref}",
                        "affect_label": "concern",
                        "vad": {"v": -0.2, "a": 0.34, "d": -0.08},
                        "intensity": 0.62,
                        "confidence": 0.78,
                        "summary_text": "相手の負荷を気にかける関係上の反応が出た。",
                    }
                )
        if any(token in normalized for token in ("嬉しい", "楽しい", "安心")):
            updates.append(
                {
                    "target_scope_type": "self",
                    "target_scope_key": "self",
                    "affect_label": "warmth",
                    "vad": {"v": 0.48, "a": 0.18, "d": 0.22},
                    "intensity": 0.65,
                    "confidence": 0.78,
                    "summary_text": "明るいやり取りに少し気持ちがほぐれた。",
                }
            )
            if person_ref is not None:
                updates.append(
                    {
                        "target_scope_type": "relationship",
                        "target_scope_key": f"self|{person_ref}",
                        "affect_label": "warmth",
                        "vad": {"v": 0.42, "a": 0.16, "d": 0.18},
                        "intensity": 0.58,
                        "confidence": 0.74,
                        "summary_text": "安心したやり取りから関係上の親しみが出た。",
                    }
                )
        return updates

    def _mock_memory_context_person(
        self,
        memory_context: dict[str, Any] | None,
    ) -> tuple[str | None, str | None]:
        # 本番と同様にAPIで渡された話者参照と表示名を対応づけて使う。
        current_input = memory_context.get("current_input") if isinstance(memory_context, dict) else None
        sender_ref = current_input.get("sender_ref") if isinstance(current_input, dict) else None
        if not isinstance(sender_ref, str) or not sender_ref.startswith("person:"):
            people_context = memory_context.get("people_context") if isinstance(memory_context, dict) else None
            for person in people_context if isinstance(people_context, list) else []:
                if not isinstance(person, dict):
                    continue
                person_ref = person.get("person_ref")
                display_name = person.get("display_name")
                if isinstance(person_ref, str) and person_ref.startswith("person:"):
                    if isinstance(display_name, str) and display_name.strip():
                        return person_ref, display_name.strip()
                    return person_ref, None
            return None, None
        interaction_context = current_input.get("interaction_context")
        participants = (
            interaction_context.get("participants")
            if isinstance(interaction_context, dict)
            else None
        )
        for participant in participants if isinstance(participants, list) else []:
            if not isinstance(participant, dict) or participant.get("person_ref") != sender_ref:
                continue
            display_name = participant.get("display_name")
            if isinstance(display_name, str) and display_name.strip():
                return sender_ref, display_name.strip()
        return sender_ref, None

    def _mock_reflection_theme(
        self,
        memory_units: Any,
        *,
        mood_state: Any = None,
        affect_state: Any = None,
    ) -> str:
        mood_summary = self._mock_reflection_support_summary(mood_state)
        if mood_summary is not None:
            return mood_summary
        affect_summary = self._mock_reflection_affect_summary(affect_state)
        if affect_summary is not None:
            return affect_summary

        # 既存 memory unit から主題を拾う。
        if isinstance(memory_units, list):
            for unit in memory_units:
                if not isinstance(unit, dict):
                    continue
                predicate = unit.get("predicate")
                if predicate == "system_status":
                    return "動作状態"
                if predicate == "daily_rhythm":
                    return "生活リズム"
                if predicate == "work_style":
                    return "働き方"
                if predicate == "likes":
                    return "好み"
                if predicate == "talk_again":
                    return "続きを話す流れ"
                if predicate == "seems":
                    return "状態理解"

                summary_text = unit.get("summary_text")
                if isinstance(summary_text, str):
                    normalized = summary_text.strip().rstrip("。")
                    if normalized:
                        return normalized[:18]

        # 既定
        return "やり取りの傾向"

    def _mock_reflection_support_summary(self, mood_state: Any) -> str | None:
        if not isinstance(mood_state, dict):
            return None
        summary_text = mood_state.get("summary_text")
        if not isinstance(summary_text, str):
            return None
        normalized = summary_text.strip().rstrip("。")
        if not normalized:
            return None
        if "緊張" in normalized or "慎重" in normalized:
            return "慎重さ"
        if "落ち着" in normalized or "前向き" in normalized:
            return "落ち着き"
        if "力を抜" in normalized or "静か" in normalized:
            return "静かな整え方"
        return normalized[:18]

    def _mock_reflection_affect_summary(self, affect_state: Any) -> str | None:
        if not isinstance(affect_state, list):
            return None
        for item in affect_state:
            if not isinstance(item, dict):
                continue
            affect_label = str(item.get("affect_label") or "").strip()
            if affect_label in {"安心", "信頼", "好意"}:
                return "信頼感"
            if affect_label in {"不安", "緊張", "concern"}:
                return "気がかり"
            summary_text = item.get("summary_text")
            if isinstance(summary_text, str):
                normalized = summary_text.strip().rstrip("。")
                if "負担" in normalized or "気にかけ" in normalized:
                    return "相手の負担への気がかり"
                if normalized:
                    return normalized[:24]
        return None

    def _mock_reflection_scope_label(self, scope_key: str) -> str:
        # 簡易表示
        normalized = scope_key.strip()
        if normalized.startswith("topic:"):
            return normalized.split(":", 1)[1]
        return normalized
