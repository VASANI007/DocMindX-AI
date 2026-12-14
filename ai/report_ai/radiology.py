"""
    Unified Diagnostic Imaging & Radiology Report Analyzer
Analyzes X-Rays, CT Scans, MRI, Ultrasound (USG), and Mammography reports
using AI vision / clinical LLM with resilient deterministic radiological fallback.
"""
import re
import io
import base64
import json
import requests
from PIL import Image, ImageDraw, ImageFont
from config.settings import GEMINI_API_KEY, GROQ_API_KEY, gemini_pool, GROQ_MODELS, DEFAULT_GEMINI_MODELS
from ai.report_ai.medical_verifier import verify_medical_document

RADIOLOGY_PATTERNS = [
    # Chest / Pulmonology
    {
        "pattern": r"\b(consolidation|pneumonia|bronchopneumonia|infiltrat\w*|patchy opacity)\b",
        "modality": "Chest X-Ray / CT",
        "finding": "Lung Consolidation / Potential Pneumonia",
        "finding_hi": "फेफड़ों में संक्रमण / निमोनिया के संकेत",
        "finding_gu": "ફેફસાંમાં ચેપ / ન્યુમોનિયાના સંકેત",
        "severity": "High",
        "explanation": "Alveolar airspace filling or inflammation in lung tissue suggesting active respiratory infection or pneumonia.",
        "recommendation": "Consult a pulmonologist or physician promptly for clinical auscultation and targeted antibiotic therapy."
    },
    {
        "pattern": r"\b(pleural effusion|costophrenic angle blunting|blunted costophrenic|fluid in pleural space)\b",
        "modality": "Chest X-Ray / Ultrasound",
        "finding": "Pleural Effusion (Fluid in Chest Cavity)",
        "finding_hi": "फेफड़ों के चारों ओर पानी भरना (प्लुरल इफ्यूजन)",
        "finding_gu": "ફેફસાંની આસપાસ પ્રવાહી ભરાવું",
        "severity": "High",
        "explanation": "Abnormal fluid accumulation within the pleural space surrounding the lungs.",
        "recommendation": "Pulmonology evaluation advised to determine underlying cause (infectious, cardiac, or inflammatory)."
    },
    {
        "pattern": r"\b(ground glass|ggo|interstitial thickening|corads|viral pneumonia)\b",
        "modality": "HRCT Chest",
        "finding": "Ground Glass Opacities (GGO) / Pneumonitis",
        "finding_hi": "फेफड़ों में ग्राउंड ग्लास ओपेसिटी (निमोनिटिस)",
        "finding_gu": "ફેફસાંમાં ગ્રાઉન્ડ ગ્લાસ ઓપેસિટી",
        "severity": "High",
        "explanation": "Hazy opacity seen on high-resolution chest CT indicating alveolar inflammation or pneumonitis.",
        "recommendation": "Monitor oxygen levels (SpO2) and consult a pulmonologist for appropriate medical management."
    },
    {
        "pattern": r"\b(cardiomegaly|enlarged cardiac shadow|ctr\s*>\s*0\.5|increased cardiothoracic)\b",
        "modality": "Chest X-Ray",
        "finding": "Cardiomegaly (Enlarged Cardiac Silhouette)",
        "finding_hi": "हृदय का आकार बढ़ना (कार्डियोमेगाली)",
        "finding_gu": "હૃદયનું કદ મોટું થવું (કાર્ડિયોમેગાલી)",
        "severity": "Medium",
        "explanation": "Enlarged heart shadow seen on chest radiograph, often related to hypertension or cardiac strain.",
        "recommendation": "Echocardiogram (2D Echo) and ECG advised under cardiologist supervision."
    },
    # Neurology / Brain
    {
        "pattern": r"\b(intracranial hemorrhage|subdural hematoma|extradural hematoma|subarachnoid bleed|acute bleed)\b",
        "modality": "Brain CT / MRI",
        "finding": "Intracranial Hemorrhage / Acute Bleed",
        "finding_hi": "मस्तिष्क में रक्तस्राव (इंतराक्रेनियल ब्लीड)",
        "finding_gu": "મગજમાં રક્તસ્રાવ",
        "severity": "Emergency",
        "explanation": "Accumulation of blood within brain parenchyma or surrounding cranial compartments.",
        "recommendation": "CRITICAL EMERGENCY: Immediate neurosurgical consultation and emergency ICU care required."
    },
    {
        "pattern": r"\b(acute infarct|diffusion restriction|ischemic stroke|dwi bright|cytotoxic edema)\b",
        "modality": "Brain MRI",
        "finding": "Acute Cerebral Infarction / Ischemic Stroke",
        "finding_hi": "मस्तिष्क में तीव्र इस्केमिक स्ट्रोक (रक्त प्रवाह अवरोध)",
        "finding_gu": "મગજમાં ઇસ્કેમિક સ્ટ્રોક",
        "severity": "Emergency",
        "explanation": "Acute compromise of cerebral blood supply causing localized brain tissue ischemia.",
        "recommendation": "CRITICAL EMERGENCY: Immediate stroke neurology team intervention and monitoring required."
    },
    # Spine & Orthopedics
    {
        "pattern": r"\b(fracture|cortical break|displaced fracture|undisplaced fracture|callus formation)\b",
        "modality": "X-Ray / CT",
        "finding": "Bone Fracture / Cortical Disruption",
        "finding_hi": "हड्डी में फ्रैक्चर / दरार",
        "finding_gu": "હાડકામાં ફ્રેક્ચર / તિરાડ",
        "severity": "High",
        "explanation": "Disruption or crack in the structural continuity of the bone cortex.",
        "recommendation": "Orthopedic consultation for immobilization (cast/splint) and pain management."
    },
    {
        "pattern": r"\b(disc herniation|disc bulge|disc extrusion|thecal sac compression|nerve root compression)\b",
        "modality": "Spine MRI",
        "finding": "Intervertebral Disc Herniation / Nerve Compression",
        "finding_hi": "स्लिप डिस्क / नस पर दबाव (डिस्क हर्निएशन)",
        "finding_gu": "સ્લિપ ડિસ્ક / નસ દબાવી (હર્નિએશન)",
        "severity": "Medium",
        "explanation": "Displaced disc material exerting pressure against adjacent nerve roots or spinal cord.",
        "recommendation": "Spine specialist review, physical therapy, core strengthening, and ergonomic posture care."
    },
    {
        "pattern": r"\b(degenerative changes|osteophyte|joint space narrowing|spondylosis|spondylitis)\b",
        "modality": "X-Ray / MRI",
        "finding": "Degenerative Changes / Spondylosis",
        "finding_hi": "हड्डियों व जोड़ों में उम्र संबंधी घिसावट",
        "finding_gu": "સાંધા અને કરોડરજ્જુનો ઘસારો",
        "severity": "Low",
        "explanation": "Age-related wear-and-tear in joints or vertebrae with narrowing and bone spur formation.",
        "recommendation": "Physiotherapy, low-impact exercise, and joint supportive care under physician guidance."
    },
    # Abdominal / Urology
    {
        "pattern": r"\b(calculus|calculi|nephrolithiasis|ureteric stone|hydronephrosis|cholelithiasis|gallstone)\b",
        "modality": "Ultrasound / CT Abdomen",
        "finding": "Calculus (Stone) / Hydronephrosis",
        "finding_hi": "पथरी (किडनी / पित्ताशय स्टोन) या सूजन",
        "finding_gu": "પથરી (કિડની / પિત્તાશય સ્ટોન)",
        "severity": "Medium",
        "explanation": "Calculus formation in the urinary tract or gallbladder causing flow resistance or dilation.",
        "recommendation": "Urology / Gastroenterology consultation for stone management, hydration, and diet planning."
    },
    {
        "pattern": r"\b(appendicitis|inflamed appendix|periappendiceal stranding)\b",
        "modality": "CT Abdomen / USG",
        "finding": "Acute Appendicitis",
        "finding_hi": "तीव्र एपेंडिसाइटिस (एपेंडिक्स में सूजन)",
        "finding_gu": "એપેન્ડિક્સમાં સોજો (એપેન્ડિસાઇટિસ)",
        "severity": "High",
        "explanation": "Acute inflammation and enlargement of the appendix.",
        "recommendation": "Urgent general surgical review for clinical examination and possible appendectomy."
    },
    # Normal / Unremarkable
    {
        "pattern": r"\b(normal study|no acute abnormality|no focal abnormality|unremarkable study|within normal limits|clear lung fields)\b",
        "modality": "Radiology",
        "finding": "Unremarkable / Normal Radiological Study",
        "finding_hi": "सामान्य रेडियोलॉजिकल रिपोर्ट (कोई बड़ी असामान्यता नहीं)",
        "finding_gu": "સામાન્ય રેડિયોલોજી રિપોર્ટ",
        "severity": "Normal",
        "explanation": "No significant structural, pathological, or acute lesions detected on this imaging study.",
        "recommendation": "Routine clinical follow-up as advised by your healthcare provider."
    }
]

class RadiologyReportAnalyzer:
    def __init__(self):
        pass

    def analyze_imaging_report(self, raw_text: str, user_lang: str = "en") -> dict:
        """
        Main entry point for Diagnostic Imaging / Radiology Report evaluation.
        Evaluates validity first, then uses AI / Deterministic regex pattern matching.
        """
        # Step 1: Universal Medical Document Verification
        doc_eval = verify_medical_document(raw_text, expected_type="radiology")
        if not doc_eval["is_valid"]:
            return {
                "is_valid_radiology_report": False,
                "total_findings": 0,
                "findings": [],
                "overall_severity": "Unknown",
                "summary": "The uploaded document does not appear to be a diagnostic radiology or imaging report. No radiological impressions were detected."
            }

        # Step 2: Try AI Structured Radiology Extraction
        ai_res = self._evaluate_with_ai(raw_text, user_lang)
        if ai_res is not None and ai_res.get("is_valid_radiology_report") and len(ai_res.get("findings", [])) > 0:
            return ai_res

        # Step 3: Resilient Deterministic Pattern Fallback
        return self._evaluate_with_patterns(raw_text, user_lang)

    def _evaluate_with_ai(self, raw_text: str, user_lang: str) -> dict | None:
        prompt = f"""
        You are a board-certified Radiologist and diagnostic imaging AI.
CRITICAL VALIDATION:
1. Verify if the following document text represents a genuine Diagnostic Imaging / Radiology Report (e.g., Chest X-Ray, Bone X-Ray, CT Scan, HRCT, MRI Brain/Spine/Joint, Ultrasound / USG, Mammography).
2. If the document is NOT a radiological report (e.g., general letter, college certificate, invoice, non-medical document), return:
{{
  "is_valid_radiology_report": false,
  "summary": "The uploaded document is not a radiological imaging report. No imaging findings detected.",
  "findings": []
}}

3. If it IS a valid radiology report:
Extract all significant radiological findings, impressions, severity (Normal, Low, Medium, High, Emergency), anatomical modality, plain-language patient explanations, and clinical recommendations.

REPORT TEXT:
\"\"\"{raw_text}\"\"\"

OUTPUT FORMAT:
Return strictly a valid JSON object matching this schema:
{{
  "is_valid_radiology_report": true,
  "modality": "X-Ray / CT Scan / MRI / Ultrasound / Other",
  "overall_severity": "Normal / Low / Medium / High / Emergency",
  "summary": "Concise 1-2 sentence overall radiological impression.",
  "findings": [
    {{
      "finding_name": "Name of finding",
      "severity": "Normal / Low / Medium / High / Emergency",
      "modality": "...",
      "explanation": "Clear explanation for patient...",
      "recommendation": "Recommended clinical action..."
    }}
  ]
}}"""

        # Try Gemini Multi-Key Failover Pool
        if gemini_pool.get_active_keys():
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"temperature": 0.1, "maxOutputTokens": 2048, "responseMimeType": "application/json"}
            }
            res_data, _, _ = gemini_pool.execute_with_failover(
                payload=payload,
                models=["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.7-flash"],
                timeout=12
            )
            if res_data:
                candidates = res_data.get("candidates", [])
                if candidates:
                    txt = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    try:
                        parsed = json.loads(txt)
                        if parsed:
                            is_rad = parsed.get("is_valid_radiology_report", True)
                            findings = parsed.get("findings", [])
                            if not is_rad or not findings:
                                return {
                                    "is_valid_radiology_report": False,
                                    "total_findings": 0,
                                    "findings": [],
                                    "overall_severity": "Unknown",
                                    "summary": parsed.get("summary", "The uploaded document is not a radiological imaging report. No imaging findings detected.")
                                }
                            return {
                                "is_valid_radiology_report": True,
                                "total_findings": len(findings),
                                "overall_severity": parsed.get("overall_severity", "Normal"),
                                "findings": findings,
                                "summary": parsed.get("summary", "")
                            }
                    except Exception as e:
                        print(f"Gemini radiology parser note: {e}")

        if GROQ_API_KEY:
            for model in GROQ_MODELS:
                try:
                    headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
                    body = {
                        "model": model,
                        "messages": [
                            {"role": "system", "content": "You are a clinical radiologist AI. Return JSON only."},
                            {"role": "user", "content": prompt}
                        ],
                        "temperature": 0.1,
                        "max_tokens": 1600,
                        "response_format": {"type": "json_object"}
                    }
                    res = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body, timeout=8)
                    if res.status_code == 200:
                        txt = res.json()["choices"][0]["message"]["content"]
                        parsed = json.loads(txt)
                        if parsed:
                            is_rad = parsed.get("is_valid_radiology_report", True)
                            findings = parsed.get("findings", [])
                            if not is_rad or not findings:
                                return {
                                    "is_valid_radiology_report": False,
                                    "total_findings": 0,
                                    "findings": [],
                                    "overall_severity": "Unknown",
                                    "summary": parsed.get("summary", "The uploaded document is not a radiological imaging report. No imaging findings detected.")
                                }
                            return {
                                "is_valid_radiology_report": True,
                                "total_findings": len(findings),
                                "overall_severity": parsed.get("overall_severity", "Normal"),
                                "findings": findings,
                                "summary": parsed.get("summary", "")
                            }
                except Exception as e:
                    print(f"Groq radiology note ({model}): {e}")

        return None

    def _evaluate_with_patterns(self, raw_text: str, user_lang: str) -> dict:
        text_lower = raw_text.lower()
        findings = []
        highest_severity = "Normal"
        sev_rank = {"Normal": 0, "Low": 1, "Medium": 2, "High": 3, "Emergency": 4}


        for item in RADIOLOGY_PATTERNS:
            if re.search(item["pattern"], text_lower):
                sev = item["severity"]
                if sev_rank.get(sev, 0) > sev_rank.get(highest_severity, 0):
                    highest_severity = sev

                disp_name = item["finding"]
                if user_lang == "hi":
                    disp_name = item["finding_hi"]
                elif user_lang == "gu":
                    disp_name = item["finding_gu"]

                findings.append({
                    "finding_name": disp_name,
                    "english_name": item["finding"],
                    "modality": item["modality"],
                    "severity": sev,
                    "explanation": item["explanation"],
                    "recommendation": item["recommendation"]
                })

        if not findings:
            return {
                "is_valid_radiology_report": False,
                "total_findings": 0,
                "findings": [],
                "overall_severity": "Unknown",
                "summary": "No specific radiological or imaging findings identified in this document. Please ensure you upload a clear X-Ray, CT Scan, MRI, or Ultrasound report."
            }

        return {
            "is_valid_radiology_report": True,
            "total_findings": len(findings),
            "overall_severity": highest_severity,
            "findings": findings,
            "summary": f"Identified {len(findings)} radiological findings with overall status '{highest_severity}'."
        }

    def annotate_radiology_image(
        self,
        image_bytes: bytes,
        report_text: str = "",
        patient_note_en: str = "",
        filename: str = "scan.jpg"
    ) -> dict:
        """
        Localizes focal radiological abnormalities (fracture line, lung opacity/consolidation,
        pleural effusion, lesion, joint narrowing, disc bulge, mass) via Vision AI and draws
        a crisp RED CIRCLE around each localized problem region on a copy of the image.
        ANTI-FABRICATION: Never draws fake red circles when normal or when Vision AI is unavailable.
        """
        if not image_bytes:
            return {"has_abnormality": False, "regions": [], "annotated_bytes": None, "filename": filename}

        try:
            orig_img = Image.open(io.BytesIO(image_bytes))
            if orig_img.mode != "RGB":
                orig_img = orig_img.convert("RGB")
            max_dim = max(orig_img.width, orig_img.height)
            if max_dim > 1400:
                scale = 1400.0 / float(max_dim)
                orig_img = orig_img.resize((int(orig_img.width * scale), int(orig_img.height * scale)), Image.Resampling.LANCZOS)
        except Exception as exc:
            return {"has_abnormality": False, "regions": [], "annotated_bytes": None, "filename": filename, "note": str(exc)}

        if not gemini_pool.get_active_keys():
            return {
                "has_abnormality": False,
                "regions": [],
                "annotated_bytes": None,
                "filename": filename,
                "note": "Focal visual red-circle localization requires active Vision AI connection."
            }

        opt_buf = io.BytesIO()
        orig_img.save(opt_buf, format="JPEG", quality=88, optimize=True)
        b64_img = base64.b64encode(opt_buf.getvalue()).decode("utf-8")

        ctx_block = f"\nPATIENT CLINICAL CONTEXT (English): {patient_note_en}" if patient_note_en else ""
        ocr_block = f"\nRADIOLOGY TEXT / IMPRESSION:\n{report_text[:2500]}" if report_text else ""

        prompt = (
            "You are a board-certified Diagnostic Radiologist analyzing this medical imaging scan "
            "(X-Ray, MRI, CT, Ultrasound).\n"
            f"{ctx_block}{ocr_block}\n\n"
            "TASK: Identify ONLY genuine visible focal abnormalities or lesions in this scan "
            "(e.g., bone fracture, lung consolidation/opacity, pleural effusion, pneumothorax, "
            "disc herniation, joint space narrowing, renal/gallstone calculus, mass).\n"
            "CRITICAL ANTI-FABRICATION RULES:\n"
            "1. If this image is NOT a medical imaging scan (e.g. it is a text lab report or prescription) "
            "OR if the scan appears NORMAL with NO focal abnormality, return has_abnormality=false and regions=[].\n"
            "2. For each genuine focal abnormality visible, provide normalized bounding coordinates "
            "[ymin, xmin, ymax, xmax] on a 0 to 1000 scale tightly enclosing ONLY the affected region.\n\n"
            "Return strictly valid JSON:\n"
            "{\n"
            '  "is_imaging_scan": true,\n'
            '  "has_abnormality": true,\n'
            '  "regions": [\n'
            '    {"box_2d": [ymin, xmin, ymax, xmax], "label": "Short finding name", "severity": "High", "confidence": 0.9}\n'
            "  ]\n"
            "}"
        )

        payload = {
            "contents": [{
                "parts": [
                    {"text": prompt},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64_img}}
                ]
            }],
            "generationConfig": {"temperature": 0.05, "maxOutputTokens": 1024, "responseMimeType": "application/json"}
        }

        parsed = None
        try:
            res_data, _, _ = gemini_pool.execute_with_failover(
                payload=payload,
                models=list(DEFAULT_GEMINI_MODELS),
                timeout=18
            )
            if res_data:
                cands = res_data.get("candidates", [])
                if cands:
                    raw_txt = cands[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    m = re.search(r"\{.*\}", raw_txt, re.DOTALL)
                    if m:
                        parsed = json.loads(m.group(0))
        except Exception as exc:
            print(f"Radiology localization notice: {exc}")

        if not parsed or not parsed.get("is_imaging_scan", True) or not parsed.get("has_abnormality"):
            return {
                "has_abnormality": False,
                "regions": [],
                "annotated_bytes": None,
                "filename": filename
            }

        raw_regions = parsed.get("regions") or []
        w, h = orig_img.size
        annotated = orig_img.copy()
        draw = ImageDraw.Draw(annotated)
        stroke_w = max(4, int(min(w, h) * 0.009))
        valid_regions = []

        for idx, reg in enumerate(raw_regions, start=1):
            box = reg.get("box_2d") or reg.get("bbox")
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                continue
            try:
                ymin, xmin, ymax, xmax = [float(v) for v in box]
            except Exception:
                continue
            # Support both 0..1000 and 0..1 normalized scales
            if max(ymin, xmin, ymax, xmax) <= 1.0:
                ymin, xmin, ymax, xmax = ymin * 1000.0, xmin * 1000.0, ymax * 1000.0, xmax * 1000.0

            x1 = max(0.0, min(w - 1.0, (xmin / 1000.0) * w))
            y1 = max(0.0, min(h - 1.0, (ymin / 1000.0) * h))
            x2 = max(0.0, min(w - 1.0, (xmax / 1000.0) * w))
            y2 = max(0.0, min(h - 1.0, (ymax / 1000.0) * h))
            if x2 <= x1 or y2 <= y1:
                continue

            cx = (x1 + x2) / 2.0
            cy = (y1 + y2) / 2.0
            radius = max(18.0, (max(x2 - x1, y2 - y1) / 2.0) * 1.15)
            rx1 = max(stroke_w, cx - radius)
            ry1 = max(stroke_w, cy - radius)
            rx2 = min(w - stroke_w, cx + radius)
            ry2 = min(h - stroke_w, cy + radius)

            # High-contrast crisp red ring with subtle outer dark contrast ring
            draw.ellipse([rx1 - 2, ry1 - 2, rx2 + 2, ry2 + 2], outline=(127, 29, 29), width=stroke_w + 2)
            draw.ellipse([rx1, ry1, rx2, ry2], outline=(239, 68, 68), width=stroke_w)

            lbl = str(reg.get("label") or f"Finding {idx}").strip()[:36]
            badge_txt = f"#{idx}: {lbl}"
            tx = int(rx1)
            ty = int(max(4, ry1 - 22))
            font_obj = ImageFont.load_default()
            tb = draw.textbbox((tx, ty), badge_txt, font=font_obj)
            draw.rectangle([tb[0] - 4, tb[1] - 2, tb[2] + 4, tb[3] + 2], fill=(220, 38, 38))
            draw.text((tx, ty), badge_txt, fill=(255, 255, 255), font=font_obj)

            valid_regions.append({
                "index": idx,
                "label": lbl,
                "severity": reg.get("severity", "Medium"),
                "confidence": reg.get("confidence", 0.85),
                "box_2d": [ymin, xmin, ymax, xmax]
            })

        if not valid_regions:
            return {"has_abnormality": False, "regions": [], "annotated_bytes": None, "filename": filename}

        out_buf = io.BytesIO()
        annotated.save(out_buf, format="JPEG", quality=88, optimize=True)
        return {
            "has_abnormality": True,
            "regions": valid_regions,
            "annotated_bytes": out_buf.getvalue(),
            "filename": filename
        }

radiology_analyzer = RadiologyReportAnalyzer()
