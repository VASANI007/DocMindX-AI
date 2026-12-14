"""Regression tests for generalized condition parity, multimodal reports, radiology red-circle annotation, note translation, and multi-script PDF generation."""

import io
import json
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from ai.disease_prediction.multilingual_symptom_extractor import (
    symptom_extractor,
    translate_clinical_note_to_english,
)
from ai.disease_prediction.predict import triage_engine
from ai.report_ai.radiology import radiology_analyzer
from ai.utils.care_recommendations import _build_local_dataset_fallback
from ai.utils.report_generator import (
    generate_diagnostic_evaluation_pdf,
    generate_pdf_report,
)


class TestGeneralizedConditionDetectionAndParity:
    @pytest.mark.parametrize(
        "user_text,expected_substr",
        [
            ("blood cancel", "Leukemia"),
            ("blood cancer", "Leukemia"),
            ("Leukemia (Blood Cancer)", "Leukemia"),
            ("hart attack", "Myocardial Infarction"),
            ("heart attack", "Myocardial Infarction"),
            ("diabities", "Diabetes"),
            ("डायबिटीज", "Diabetes"),
            ("ડાયાબિટીસ", "Diabetes"),
            ("हार्ट अटैक", "Myocardial Infarction"),
            ("maleria", "Malaria"),
            ("dengue", "Dengue"),
            ("asthma", "Asthma"),
            ("pneumonia", "Pneumonia"),
        ],
    )
    def test_detect_disease_from_text_generalized(self, user_text, expected_substr):
        matched = symptom_extractor._detect_disease_from_text(user_text)
        assert matched and matched.get("name"), f"Expected a disease match for {user_text!r}, got {matched!r}"
        assert expected_substr.lower() in matched["name"].lower(), (
            f"For {user_text!r}, expected substring {expected_substr!r}, got {matched!r}"
        )

    def test_negated_disease_not_matched_positive(self):
        matched = symptom_extractor._detect_disease_from_text("no blood cancer, only mild fever")
        assert matched is None or "leukemia" not in str(matched.get("name", "")).lower()

    @pytest.mark.parametrize(
        "phrase,expected_substr",
        [
            ("blood cancel", "Leukemia"),
            ("hart attack", "Myocardial Infarction"),
            ("diabities", "Diabetes"),
        ],
    )
    def test_extractor_recognizes_condition_without_fabricating_symptoms(self, phrase, expected_substr):
        res = symptom_extractor.extract_symptoms_and_medicines(phrase, offline=True)
        chief = res.get("detected_chief_condition") or res.get("detected_disease") or {}
        assert chief.get("name"), f"Expected detected_chief_condition for {phrase!r}"
        assert expected_substr.lower() in chief["name"].lower()
        # Clinical safety invariant: never fabricate phantom symptoms when user only typed a disease name
        assert res.get("symptom_ids") == []

    def test_dropdown_and_text_condition_produce_matching_top_disease_and_care(self):
        # Simulate "blood cancel" detected condition + empty explicit symptom IDs (parity with Major Condition)
        eval_res = triage_engine.evaluate_symptoms(
            selected_symptom_ids=[],
            age_group="21–30",
            gender="Male",
            chief_condition="Leukemia (Blood Cancer)",
        )
        preds = eval_res.get("ranked_conditions") or []
        assert preds, "Expected Leukemia (Blood Cancer) in ranked_conditions"
        assert "leukemia" in str(preds[0].get("name", "")).lower()

        # Verify age-implausible geriatric conditions are excluded for young adult
        disease_names_low = [str(p.get("name", "")).lower() for p in preds]
        assert not any("prostate" in d for d in disease_names_low)

        # Verify care recommendation fallback does NOT return trivial mild hydration summary
        care = _build_local_dataset_fallback(
            symptoms=[],
            user_context={"age_group": "21–30", "gender": "Male", "is_emergency": False},
            top_condition="Leukemia (Blood Cancer)",
            lang_code="en",
        )
        summary_low = str(care.get("summary", "")).lower()
        assert "prompt hydration" not in summary_low
        assert care.get("summary", "").strip() != ""


class TestMultilingualClinicalNoteTranslation:
    def test_english_note_preserved(self):
        res = translate_clinical_note_to_english("Right chest pain for 3 days", offline=True)
        assert res["english"] == "Right chest pain for 3 days"
        assert res["original"] == "Right chest pain for 3 days"

    def test_offline_hindi_and_gujarati_notes_normalize_gracefully(self):
        res_hi = translate_clinical_note_to_english("पेट में दर्द और बुखार", offline=True)
        assert isinstance(res_hi["english"], str) and res_hi["english"].strip()
        assert res_hi["detected_language"] in ("hi", "hindi", "en", "mixed", "auto")

        res_gu = translate_clinical_note_to_english("છાતીમાં દુખાવો છે", offline=True)
        assert isinstance(res_gu["english"], str) and res_gu["english"].strip()

    def test_empty_note_returns_empty(self):
        res = translate_clinical_note_to_english("   ", offline=True)
        assert res["english"] == ""
        assert res["translated"] is False


class TestRadiologyRedCircleAnnotation:
    @staticmethod
    def _dummy_xray_bytes():
        img = Image.new("RGB", (400, 300), color=(25, 30, 40))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        return buf.getvalue()

    def test_no_fake_circles_when_api_unavailable(self, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        raw = self._dummy_xray_bytes()
        with patch("ai.report_ai.radiology.gemini_pool.get_active_keys", return_value=[]):
            res = radiology_analyzer.annotate_radiology_image(
                image_bytes=raw,
                report_text="Chest X-Ray film",
                patient_note_en="Right chest pain",
                filename="chest_xray.jpg",
            )
        assert res["has_abnormality"] is False
        assert res["annotated_bytes"] is None
        assert res["regions"] == []

    def test_mocked_vision_bbox_draws_red_circle(self):
        raw = self._dummy_xray_bytes()
        mock_res_data = {
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": json.dumps({
                            "is_imaging_scan": True,
                            "has_abnormality": True,
                            "regions": [
                                {
                                    "label": "Right Lower Zone Opacity",
                                    "severity": "High",
                                    "box_2d": [300, 400, 600, 700],
                                    "confidence": 0.92,
                                }
                            ],
                        })
                    }]
                }
            }]
        }

        with patch("ai.report_ai.radiology.gemini_pool.get_active_keys", return_value=["DUMMY"]), \
             patch("ai.report_ai.radiology.gemini_pool.execute_with_failover", return_value=(mock_res_data, "gemini-mock", 0)):
            res = radiology_analyzer.annotate_radiology_image(
                image_bytes=raw,
                report_text="Patchy opacity in right lower zone.",
                patient_note_en="Right chest pain",
                filename="chest_xray.jpg",
            )

        assert res["has_abnormality"] is True
        assert len(res["regions"]) == 1
        assert res["annotated_bytes"] is not None

        ann = Image.open(io.BytesIO(res["annotated_bytes"]))
        # Verify red pixels exist in the annotated image (R dominant)
        red_pixels = [
            p for p in ann.getdata()
            if p[0] > 170 and p[1] < 95 and p[2] < 95
        ]
        assert len(red_pixels) > 40, "Expected visible red circle pixels on annotated scan"


class TestMultiScriptPdfGeneration:
    @pytest.mark.parametrize(
        "lang,sample_title",
        [
            ("en", "Acute Bronchitis and Right Lower Lobe Opacity"),
            ("hi", "ल्यूकेमिया (रक्त कैंसर) - मुख्य नैदानिक मूल्यांकन"),
            ("gu", "લ્યુકેમિયા (બ્લડ કેન્સર) - મુખ્ય મૂલ્યાંકન"),
        ],
    )
    def test_both_pdfs_render_latin_and_indic_scripts_and_embed_xray(self, lang, sample_title):
        import pdfplumber

        img = Image.new("RGB", (400, 300), color=(30, 35, 45))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        ann_bytes = buf.getvalue()

        pdf1_bytes = generate_pdf_report(
            user_context={"age_group": "Adult", "gender": "Male", "state": "Gujarat", "language": lang},
            triage_result={
                "urgency": "High",
                "red_flags": ["Persistent fever"],
                "symptoms": ["Fever", "Fatigue"],
                "ranked_conditions": [{"name": sample_title, "match_score": 88, "icd_code": "C95.9", "category": "Hematology"}],
            },
            care_recommendations={"summary": f"{sample_title} — Consult hematologist promptly.", "medicines": [], "precautions": ["Avoid self-medication"]},
            lang_code=lang,
        ).getvalue()

        pdf2_bytes = generate_diagnostic_evaluation_pdf(
            doc_name="chest_xray_01.jpg",
            doc_type="Diagnostic Imaging / Radiology Report",
            age_group="Adult",
            gender="Male",
            findings=[{"structure": "Right Lower Lobe", "finding": "Focal opacity", "severity": "High", "clinical_notes": sample_title}],
            breakdown_text=f"### Summary\n{sample_title}\n- Consult pulmonologist.",
            total_eval=1,
            abnormal_count=1,
            overall_status="Needs Attention",
            lang_code=lang,
            patient_note_en="Right chest pain for 3 days",
            annotated_images=[{
                "filename": "chest_xray_01.jpg",
                "annotated_bytes": ann_bytes,
                "regions": [{"label": "Opacity", "anatomical_region": "Right Lower Lobe", "severity": "High"}],
            }],
        ).getvalue()

        # Verify PDF size optimization (< 350 KB)
        assert 2000 < len(pdf1_bytes) < 350_000
        assert 2000 < len(pdf2_bytes) < 350_000

        with pdfplumber.open(io.BytesIO(pdf1_bytes)) as p1:
            txt1 = "\n".join(pg.extract_text() or "" for pg in p1.pages)
        with pdfplumber.open(io.BytesIO(pdf2_bytes)) as p2:
            txt2 = "\n".join(pg.extract_text() or "" for pg in p2.pages)
            total_embedded_images = sum(len(pg.images) for pg in p2.pages)

        assert "\x00" not in txt1 and "\x00" not in txt2
        assert "C95.9" in txt1 and ("DOCMINDX" in txt1.upper() or "Clinical" in txt1)
        assert "Right Lower Lobe" in txt2 and "Right chest pain for 3 days" in txt2
        assert total_embedded_images >= 1, "Expected annotated radiology image embedded in PDF"
