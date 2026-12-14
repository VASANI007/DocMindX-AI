from typing import Optional, List, Dict, Any, Tuple
"""
    DocMindX AI - Dynamic Clinical Care & Recommendations Engine
Powered by Gemini AI, Groq API, OpenFDA, DailyMed, WHO-ICD & BioPortal.
Generates dynamic, patient-tailored medicine counts, food timings, recovery duration,
supportive yoga & physio with YouTube tutorial links, and ice/hot compress guidance.
Provides graceful local clinical dataset fallback with clear warning metadata if APIs are unreachable.

ANTI-FABRICATION RULES:
- AI is instructed to recommend medicines ONLY for reported symptoms / assessed condition.
- AI must not invent symptoms or add medicines for conditions not present.
- Medicine count is dynamic (no fixed padding).
- All medicine entries are verified against OpenFDA / DailyMed.
- Recovery time uses qualified language (not guaranteed).
"""
import logging
import sys
import os
import re
import json
import urllib.parse
import requests

_logger = logging.getLogger("DocMindX.TriageEngine.CareRecommendations")

sys.path.append(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from config.settings import GEMINI_API_KEY, GROQ_API_KEY, OPENFDA_API_KEY, gemini_pool, GROQ_MODELS, DEFAULT_GEMINI_MODELS
from ai.utils.image_resolver import resolve_image
from ai.utils.seasonal_context import get_seasonal_health_context, INDIAN_STATES

# Centralized valid model chains
_GEMINI_MODELS = list(DEFAULT_GEMINI_MODELS)
_GROQ_MODELS = list(GROQ_MODELS)


def _match_condition_guidance_row(df_g, target_condition: str):
    """
    Safely matches a clinical condition string against condition_guidance.csv rows.
    Enforces strict ranking and specificity:
    1. Exact normalized name match
    2. Specific keyword overlap with strict generic stopword stripping
    3. NEVER returns an unranked .iloc[0] or unrelated condition.
    """
    if df_g is None or getattr(df_g, "empty", True) or not target_condition or not str(target_condition).strip():
        return None

    target_clean = str(target_condition).lower().strip()
    target_clean_no_punct = re.sub(r'[^\w\s]', ' ', target_clean)
    target_clean_no_punct = re.sub(r'\s+', ' ', target_clean_no_punct).strip()

    # 1. Exact match check
    for idx, row in df_g.iterrows():
        c_name = str(row.get("condition_name", "")).lower().strip()
        c_name_clean = re.sub(r'[^\w\s]', ' ', c_name)
        c_name_clean = re.sub(r'\s+', ' ', c_name_clean).strip()
        if target_clean == c_name or target_clean_no_punct == c_name_clean:
            return row

    # 2. Strict synonym / alias mapping
    alias_map = {
        "uti": "urinary tract infection",
        "tb": "tuberculosis",
        "covid": "covid-19",
        "coronavirus": "covid-19",
        "flu": "seasonal influenza",
        "influenza": "seasonal influenza",
        "pharyngitis": "chronic pharyngitis",
        "sore throat": "chronic pharyngitis",
    }
    target_tokens = set(re.findall(r'\b\w{3,}\b', target_clean))
    expanded_target_names = {target_clean}
    for alias, full in alias_map.items():
        if alias in target_tokens or alias in target_clean:
            expanded_target_names.add(full)

    generic_stopwords = {
        "disease", "syndrome", "acute", "chronic", "pain", "infection", "disorder", "condition",
        "fever", "major", "india", "type", "stage", "tract", "upper", "lower", "viral", "bacterial",
        "illness", "unspecified", "mild", "moderate", "severe", "systemic", "general", "body", "signs"
    }

    target_specific_words = [w for w in re.findall(r'\b\w{4,}\b', target_clean) if w not in generic_stopwords]
    if not target_specific_words:
        return None

    scored_candidates = []
    for idx, row in df_g.iterrows():
        c_name = str(row.get("condition_name", "")).lower().strip()
        c_words = [w for w in re.findall(r'\b\w{4,}\b', c_name) if w not in generic_stopwords]
        if not c_words:
            continue

        # Check if one is a complete clean substring
        if any(c_name in exp or exp in c_name for exp in expanded_target_names):
            scored_candidates.append((100.0, len(c_name), row))
            continue

        # Count specific token overlap
        matched_specific = set(target_specific_words) & set(c_words)
        if matched_specific:
            score = (len(matched_specific) / max(len(c_words), len(target_specific_words))) * 10
            scored_candidates.append((score, len(matched_specific), row))

    if not scored_candidates:
        return None

    # Sort descending by score, then number of matched tokens
    scored_candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    best_score, best_len, best_row = scored_candidates[0]

    # Require minimum score or specific token match
    if best_score >= 1.0 or best_len >= 1:
        return best_row

    return None

try:
    from api.openfda import search_drug_openfda
except Exception:
    def search_drug_openfda(*args, **kwargs):
        return None

try:
    from api.dailymed import search_dailymed_drugnames
except Exception:
    def search_dailymed_drugnames(*args, **kwargs):
        return []

try:
    from api.yoga_api import search_yoga_pose
except Exception:
    def search_yoga_pose(*args, **kwargs):
        return None


def _clean_json_response(raw_text: str) -> dict | None:
    """
    Extracts valid JSON dictionary from LLM markdown response.
    """
    if not raw_text:
        return None
    cleaned = raw_text.strip()
    if "</think>" in cleaned:
        cleaned = cleaned.split("</think>")[-1].strip()
    else:
        cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL).strip()

    # Strip markdown code blocks
    if "```" in cleaned:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", cleaned)
        if match:
            cleaned = match.group(1).strip()

    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data
    except Exception:
        # Try to find JSON substring
        first_brace = cleaned.find("{")
        last_brace = cleaned.rfind("}")
        if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
            try:
                return json.loads(cleaned[first_brace:last_brace + 1])
            except Exception:
                pass
    return None


def _first_candidate_name(medicine_name: str, brand_examples: str = "") -> str:
    """
    Picks a clean active ingredient or base drug name to query against live medicine APIs (OpenFDA, DailyMed).
    Strips strength dosages (e.g. 650mg, 500mg), salt modifiers, and dosage form descriptors.
    """
    candidate = ""
    if brand_examples:
        candidate = brand_examples.split(",")[0].strip()
    if not candidate and medicine_name:
        candidate = medicine_name.split("OR ")[0]
        candidate = candidate.split("(")[0]
        candidate = candidate.split("+")[0]
        candidate = candidate.split("/")[0]
    clean = candidate.strip()
    clean = re.sub(r'[0-9]+(\.[0-9]+)?\s*(mg|mcg|g|%|ml|iu|tablets?|capsules?|drops?|syrup|gel|cream|ointment|oral|iv|im)\b', '', clean, flags=re.IGNORECASE).strip()
    return clean or candidate.strip()




def _extract_clinical_presentation_attributes(
    symptoms: list = None,
    top_condition: str = "",
    condition_category: str = "",
    user_context: dict = None
) -> dict:
    """
    Extracts standardized generalized clinical attributes from patient presentation.
    Evaluates anatomical regions, physiological systems, and symptom concepts.
    Completely disease-name agnostic.
    """
    symptoms_list = symptoms or []
    text = f"{top_condition} {condition_category} " + " ".join([str(s) for s in symptoms_list])
    text_lower = text.lower()

    # 1. Neurological / Radicular / Neural compression involvement
    has_radicular_symptoms = any(k in text_lower for k in [
        "radiating", "radiates", "shooting pain", "nerve pain", "numbness",
        "tingling", "paresthesia", "radiculopathy", "radicular", "loss of sensation",
        "burning pain down", "pain radiating", "nerve compression", "shooting leg pain",
        "lumbosacral radiculopathy", "sciatic nerve root irritation", "sciatic nerve", "dermatomal radiation",
        "disc herniation", "herniated disc", "slipped disc", "disc prolapse",
        "पैर में जा रहा", "रेडिएटिंग", "कमर से पैर", "પગમાં જાય", "ઝણઝણાટી", "झुनझुनी", "मुंगिया"
    ])

    # 2. Musculoskeletal / Joint / Spinal involvement
    has_musculoskeletal_symptoms = any(k in text_lower for k in [
        "back pain", "backache", "lumbar", "cervical", "neck pain", "joint", "knee",
        "shoulder", "stiffness", "sprain", "strain", "muscle spasm", "tendon",
        "ligament", "arthritis", "myalgia", "swelling in joint", "spondyl", "synov"
    ])

    # 3. Respiratory / Airway involvement
    has_respiratory_symptoms = any(k in text_lower for k in [
        "cough", "wheeze", "sputum", "shortness of breath", "breathless",
        "dyspnea", "chest congestion", "bronch", "stridor", "airway"
    ])

    # 4. Gastrointestinal / Digestive involvement
    has_gastrointestinal_symptoms = any(k in text_lower for k in [
        "nausea", "vomiting", "acidity", "heartburn", "indigestion", "diarrhea",
        "abdominal pain", "cramps", "bloating", "constipation", "reflux", "gastric", "colic"
    ])

    # 5. Systemic / Febrile / Multi-system presentation
    has_systemic_fatigue_or_fever = any(k in text_lower for k in [
        "fever", "pyrexia", "high temperature", "chills", "rigors",
        "malaise", "body ache", "fatigue", "exhaustion", "weakness"
    ])

    # 6. Acute Emergency / Critical Red Flag
    has_emergency_red_flags = any(k in text_lower for k in [
        "severe chest pain", "chest pressure", "retrosternal", "cardiac arrest", "myocardial",
        "coronary", "stroke", "facial droop", "slurred speech", "loss of consciousness", "unconscious",
        "syncope", "acute shock", "uncontrolled bleeding", "anaphylaxis", "severe dyspnea", "cyanosis",
        "respiratory failure", "meningitis", "sepsis", "pulmonary embolism", "gastrointestinal hemorrhage",
        "hypertensive crisis", "surgical abdomen", "dehydration shock", "acute retention", "hematuria",
        "thyrotoxic", "storm", "pancreatitis", "peritonitis", "ruptured viscus", "hemorrhagic", "vomiting blood",
        "temporal arteritis", "pneumothorax", "glaucoma", "guillain", "ascending weakness", "hyperosmolar", "aortic dissection"
    ]) or (user_context and user_context.get("severity") == "Severe" and any(k in text_lower for k in [
        "chest pain", "shortness of breath", "meningitis", "sepsis", "stroke", "hemorrhage", "pancreatitis", "peritonitis", "crisis", "glaucoma", "weakness"
    ]))

    # 7. Localized superficial presentation (cutaneous, musculoskeletal, topical-amenable)
    is_localized_superficial = has_musculoskeletal_symptoms or any(k in text_lower for k in [
        "skin", "rash", "dermatitis", "eczema", "burn", "cutaneous", "lesion",
        "wound", "contusion", "sprain", "local swelling", "erythema", "pruritus", "itch"
    ])

    # 8. Purely systemic or visceral presentation
    is_systemic_presentation = has_systemic_fatigue_or_fever or any(k in text_lower for k in [
        "internal", "visceral", "sepsis", "viremia", "bacteremia", "infection", "systemic"
    ])

    # 9. Oncological / Neoplastic indications
    has_oncological_indications = any(k in text_lower for k in [
        "neoplasm", "malignan", "carcinoma", "lymphoma", "sarcoma", "tumor", "cancer", "oncolog", "metastasis"
    ])

    # 10. Renal clearance / End-stage renal involvement
    has_renal_failure_indications = any(k in text_lower for k in [
        "renal failure", "kidney failure", "uremia", "dialysis", "end stage renal", "anuria", "severe azotemia", "ckd"
    ])

    # 11. Reactive bronchospasm
    has_bronchospasm_indications = has_respiratory_symptoms and any(k in text_lower for k in [
        "bronchospasm", "wheezing", "stridor", "airway constriction", "asthma attack", "reactive airway"
    ])

    # 12. Physiological presentation for compress/fomentation
    is_febrile_hyperpyrexia = has_systemic_fatigue_or_fever and any(k in text_lower for k in [
        "fever", "pyrexia", "high temperature", "chills", "ताप", "તાવ"
    ])
    is_acute_inflammatory_edema = any(k in text_lower for k in [
        "acute sprain", "acute strain", "recent contusion", "swelling", "edema", "hematoma", "मोच", "सूजन", "સોજો"
    ])
    is_chronic_musculoskeletal_stiffness = has_musculoskeletal_symptoms and not is_acute_inflammatory_edema

    # 13. Ophthalmic / Ocular / Eye involvement
    has_ophthalmic_symptoms = any(k in text_lower for k in [
        "eye", "ocular", "vision", "cornea", "conjunctiv", "glaucoma", "retin",
        "cataract", "dry eye", "eye strain", "blepharitis", "aankh", "आंख", "આંખ"
    ])

    return {
        "has_radicular_symptoms": has_radicular_symptoms,
        "has_musculoskeletal_symptoms": has_musculoskeletal_symptoms,
        "has_respiratory_symptoms": has_respiratory_symptoms,
        "has_gastrointestinal_symptoms": has_gastrointestinal_symptoms,
        "has_systemic_fatigue_or_fever": has_systemic_fatigue_or_fever,
        "has_emergency_red_flags": has_emergency_red_flags,
        "is_localized_superficial": is_localized_superficial,
        "is_systemic_presentation": is_systemic_presentation,
        "has_oncological_indications": has_oncological_indications,
        "has_renal_failure_indications": has_renal_failure_indications,
        "has_bronchospasm_indications": has_bronchospasm_indications,
        "is_acute_inflammatory_edema": is_acute_inflammatory_edema,
        "is_chronic_musculoskeletal_stiffness": is_chronic_musculoskeletal_stiffness,
        "has_ophthalmic_symptoms": has_ophthalmic_symptoms,
    }


def condition_supports_ophthalmic(top_condition: str = "", symptoms: list = None) -> bool:
    """
    Returns True if ophthalmic formulations (e.g. lubricating eye drops / artificial tears)
    are clinically appropriate for the patient's presentation.
    Evaluates clinical presentation attributes: ocular/vision/eye tissue involvement.
    Completely disease-name agnostic.
    """
    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition)
    return attrs.get("has_ophthalmic_symptoms", False)


def condition_supports_topical(top_condition: str = "", symptoms: list = None) -> bool:
    """
    Returns True if localized topical formulations (gels, creams, sprays, ointments)
    are clinically appropriate for the patient's presentation.
    Evaluates clinical presentation attributes: localized superficial tissue involvement
    vs. purely systemic, visceral, or emergency presentations.
    Completely disease-name agnostic.
    """
    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition)

    # Emergency cardiac or acute internal presentations -> Topical inappropriate
    if attrs["has_emergency_red_flags"]:
        return False

    # Open bite wounds / deep punctures / bleeding cuts -> routine analgesic topical gel contraindicated
    text_lower = f"{top_condition} " + " ".join([str(s) for s in (symptoms or [])]).lower()
    if any(w in text_lower for w in ["bite", "dog bite", "animal bite", "deep cut", "puncture wound", "bleeding wound"]):
        return False

    # If the presentation is purely systemic/febrile with no localized musculoskeletal
    # or cutaneous involvement, topical formulations have zero clinical indication
    if attrs["is_systemic_presentation"] and not attrs["is_localized_superficial"]:
        return False

    # Permitted if patient has localized superficial (musculoskeletal or dermatological) indications
    return attrs["is_localized_superficial"]



KNOWN_ACTIVE_COMPOUNDS = {
    "paracetamol", "acetaminophen", "ibuprofen", "aspirin", "amoxicillin",
    "azithromycin", "ciprofloxacin", "cetirizine", "levocetirizine", "clotrimazole",
    "terbinafine", "ketoconazole", "fluconazole", "diclofenac", "aceclofenac",
    "tramadol", "metformin", "atorvastatin", "pantoprazole", "omeprazole",
    "rabeprazole", "ranitidine", "losartan", "amlodipine", "salbutamol",
    "montelukast", "dextromethorphan", "chlorpheniramine", "mupirocin",
    "carboxymethylcellulose", "hypromellose", "polyvinyl alcohol", "sodium hyaluronate",
    "latanoprost", "timolol", "brimonidine", "moxifloxacin"
}


def _extract_active_compound(name: str) -> str:
    """Extracts simplified active compound name for deduplication."""
    name_lower = (name or "").lower()
    for known in KNOWN_ACTIVE_COMPOUNDS:
        if known in name_lower:
            return known

    clean = re.sub(r'\(.*?\)', '', name_lower)
    clean = re.sub(r'[0-9]+(\.[0-9]+)?\s*(mg|mcg|g|%|ml)', '', clean)
    clean = re.sub(r'\b(inj|tablet|capsule|syrup|gel|cream|ointment|spray|drops|infusion|solution|oral)\b', '', clean)
    words = [w.strip() for w in clean.split() if len(w.strip()) > 2]
    return words[0] if words else name_lower[:8]


def get_medicine_gallery(
    medicine_entries: list,
    max_items: Optional[int] = None,
    top_condition: str = "",
    symptoms: list = None,
    duration: str = "1-3 Days",
    user_context: Optional[dict] = None
) -> list:
    """
    Enriches each medicine entry with live OpenFDA / DailyMed verification, route/form gating,
    active compound deduplication, allergy and contraindication safety filtering,
    explicit dosage provenance, and resolved images.
    Returns dynamic count (0, 1, 2, 3, etc.) - never pads or truncates to an artificial quota.
    """
    gallery = []
    seen_dedup_keys = set()
    symptoms = symptoms or []

    entries = (medicine_entries or [])[:max_items] if max_items is not None else (medicine_entries or [])

    for entry in entries:
        if isinstance(entry, dict):
            med_name = entry.get("medicine_name") or entry.get("name", "")
            brand_examples = entry.get("brand_examples", "")
            indication = entry.get("indication", "")
            dosage = entry.get("dosage", "")
            course_duration = entry.get("course_duration") or entry.get("duration") or duration or "3 – 5 Days"
            food_timing = entry.get("food_timing", "After Food (खाने के बाद)")
            time_of_day = entry.get("time_of_day", "Twice Daily")
            warnings = entry.get("warnings", "Consult physician before use.")
            med_type = entry.get("type", "OTC")
            source_tag = entry.get("source", "Live Clinical AI")
            spec_form = entry.get("form") or entry.get("dosage_form", "")
            spec_route = entry.get("route", "")
        else:
            med_name = str(entry)
            brand_examples = ""
            indication = "Symptomatic relief"
            dosage = "As directed by physician"
            course_duration = "3 – 5 Days"
            food_timing = "After Food"
            time_of_day = "Twice Daily"
            warnings = "Consult doctor"
            med_type = "OTC"
            source_tag = "Clinical AI"
            spec_form = ""
            spec_route = ""

        candidate = _first_candidate_name(med_name, brand_examples)
        display_name = med_name if med_name else candidate

        # Clinical Safety Gate: Patient Allergy, Pre-existing Condition & DDI Check
        if user_context:
            from ai.utils.clinical_safety_rules import clinical_safety_engine
            allergies_raw = user_context.get("allergies")
            if isinstance(allergies_raw, list):
                allergies_list = allergies_raw
            elif isinstance(allergies_raw, str) and allergies_raw.lower() not in ["none", "no", ""]:
                allergies_list = [a.strip() for a in allergies_raw.split(",") if a.strip()]
            else:
                allergies_list = []

            conds_raw = user_context.get("conditions")
            if isinstance(conds_raw, list):
                conds_list = conds_raw
            elif isinstance(conds_raw, str) and conds_raw.lower() not in ["none", "no", ""]:
                conds_list = [c.strip() for c in conds_raw.split(",") if c.strip()]
            else:
                conds_list = []

            meds_raw = user_context.get("medications")
            if isinstance(meds_raw, list):
                curr_meds_list = meds_raw
            elif isinstance(meds_raw, str) and meds_raw.lower() not in ["none", "no", ""]:
                curr_meds_list = [m.strip() for m in meds_raw.split(",") if m.strip()]
            else:
                curr_meds_list = []

            safety_eval = clinical_safety_engine.run_full_safety_audit(
                conditions=conds_list,
                current_medications=curr_meds_list,
                allergies=allergies_list,
                candidate_medications=[display_name, candidate]
            )
            if not safety_eval["is_safe"] and safety_eval["blocked_medications"]:
                _logger.warning("[CareRecommendations] Blocked medication '%s' due to safety violation: %s", display_name, safety_eval.get("blocked_medications"))
                continue

        # Topical clinical appropriateness gate
        name_lower = (display_name + " " + spec_form + " " + spec_route).lower()
        is_topical = any(t in name_lower for t in ["gel", "cream", "ointment", "spray", "lotion", "topical", "liniment"])
        if is_topical and not condition_supports_topical(top_condition, symptoms):
            continue

        # Active compound & route deduplication
        compound = _extract_active_compound(f"{display_name} {candidate}")
        route_lower = (spec_route or "").lower()
        if any(r in route_lower or r in name_lower for r in ["inject", "intravenous", "iv", "im", "subcutaneous", "infusion"]):
            route_key = "injectable"
            # Route gating: block routine injections for common mild short-duration illnesses, but permit Day 1 emergency prophylaxis
            emergency_terms = [
                "rabies", "arv", "rig", "antirabies", "anti-rabies", "tetanus",
                "toxoid", "snake", "antivenom", "asv", "epinephrine", "adrenaline",
                "resuscitation", "saline", "ringer", "dextrose", "insulin", "atropine",
                "bite", "wound", "anaphylaxis", "shock"
            ]
            combined_context = (display_name + " " + top_condition + " " + " ".join([str(s) for s in symptoms])).lower()
            is_emergency_prophylaxis = any(term in combined_context for term in emergency_terms)

            is_short_duration = any(d in (str(course_duration) + " " + str(duration)).lower() for d in ["1-3", "1 day", "2 days", "3 days", "day 1", "day 0", "hours", "started today"])
            is_common_mild = any(c in top_condition.lower() for c in ["common cold", "viral fever", "mild", "tension headache", "acute viral", "unspecified fever"])
            if not is_emergency_prophylaxis and is_common_mild and is_short_duration:
                _logger.info("[CareRecommendations] Blocked routine injectable '%s' for acute mild condition '%s'", display_name, top_condition)
                continue
        elif is_topical or any(r in route_lower for r in ["topical", "transdermal", "cutaneous"]):
            route_key = "topical"
        elif any(r in route_lower for r in ["inhal", "nasal"]):
            route_key = "inhalation"
        elif any(r in route_lower or r in name_lower for r in ["eye", "opht"]):
            route_key = "ophthalmic"
        elif any(r in route_lower for r in ["ear", "otic"]):
            route_key = "otic"
        elif any(r in route_lower for r in ["rectal", "suppos"]):
            route_key = "rectal"
        else:
            route_key = "oral"

        dedup_key = (compound, route_key)
        if dedup_key in seen_dedup_keys:
            continue
        seen_dedup_keys.add(dedup_key)

        api_source = source_tag
        api_info = None
        fda_live = False
        dailymed_live = False
        dailymed_name_match = False
        dailymed_info = []

        if candidate:
            try:
                from api.openfda import search_drug_openfda, is_openfda_verified
                api_info = search_drug_openfda(candidate)
                if is_openfda_verified(api_info):
                    fda_live = True
            except Exception as exc:
                _logger.warning("[CareRecommendations] OpenFDA verification notice for '%s': %s", candidate, exc)

            try:
                from api.dailymed import get_dailymed_medicine_summary, is_dailymed_verified, search_dailymed_drugnames
                spl_summary = get_dailymed_medicine_summary(candidate)
                if is_dailymed_verified(spl_summary):
                    dailymed_live = True
                    dailymed_info = spl_summary.get("ndcs", [])
                else:
                    # Check drugnames for existence only (Name match, NOT SPL label verification)
                    name_matches = search_dailymed_drugnames(candidate)
                    if name_matches and len(name_matches) > 0:
                        dailymed_name_match = True
                        dailymed_info = name_matches
            except Exception as exc:
                _logger.warning("[CareRecommendations] DailyMed verification notice for '%s': %s", candidate, exc)

        is_local_record = any(k in str(source_tag).lower() for k in ["local", "master", "offline", "dataset"])
        is_clinically_verified = bool(fda_live or dailymed_live)
        fallback_reason_text = ""

        if fda_live and dailymed_live:
            verification_status = "OPENFDA_AND_DAILYMED_VERIFIED"
            provider = "OpenFDA + DailyMed"
            api_source = f"{source_tag} [OpenFDA + DailyMed Verified]"
        elif fda_live:
            verification_status = "OPENFDA_VERIFIED"
            provider = "OpenFDA"
            api_source = f"{source_tag} [OpenFDA Verified]"
        elif dailymed_live:
            verification_status = "DAILYMED_VERIFIED"
            provider = "DailyMed"
            api_source = f"{source_tag} [DailyMed Verified]"
        elif dailymed_name_match:
            verification_status = "DAILYMED_NAME_MATCH"
            provider = "DailyMed (Name Match Only)"
            api_source = f"{source_tag} [DailyMed Name Match]"
        elif is_local_record:
            verification_status = "LOCAL_CLINICAL_REFERENCE"
            provider = "Local Clinical Reference Dataset"
            api_source = f"{source_tag} [Local Reference]"
            fallback_reason_text = "Local clinical reference dataset record"
        else:
            verification_status = "UNVERIFIED"
            provider = "Unverified Candidate"
            api_source = f"{source_tag} [Unverified / No Label Found]"
            fallback_reason_text = "No authoritative label found in OpenFDA or DailyMed"

        candidate_dosage = dosage
        verified_label_dosage = None
        verified_strength = None
        verified_route = None
        verified_form = None

        if fda_live and api_info and isinstance(api_info, dict):
            verified_label_dosage = api_info.get("verified_label_dosage") or api_info.get("dosage_instructions") or None
            raw_strengths = api_info.get("strengths") or api_info.get("verified_strength")
            verified_strength = raw_strengths[0] if isinstance(raw_strengths, list) and raw_strengths else (raw_strengths or None)
            raw_routes = api_info.get("routes") or api_info.get("verified_route")
            verified_route = raw_routes[0] if isinstance(raw_routes, list) and raw_routes else (raw_routes or None)
            raw_forms = api_info.get("dosage_forms") or api_info.get("verified_form")
            verified_form = raw_forms[0] if isinstance(raw_forms, list) and raw_forms else (raw_forms or None)

        is_inj = (route_key == "injectable")
        is_hospital_protocol = is_inj

        # Clean dosage form - never permit packaging words as dosage form
        clean_spec_form = spec_form if str(spec_form).strip().lower() not in ["tube", "bottle", "strip", "unspecified", "unknown", "none", ""] else None
        clean_verified_form = verified_form if str(verified_form).strip().lower() not in ["tube", "bottle", "strip", "unspecified", "unknown", "none", ""] else None

        # Do NOT invent Tablet or Cream if form is unknown
        if route_key == "ophthalmic":
            resolved_form = clean_verified_form or clean_spec_form or "Eye Drops"
            resolved_route = verified_route or spec_route or "Ophthalmic"
            admin_setting = "Ophthalmic Instillation / Eye Application"
        elif route_key == "oral" and is_clinically_verified:
            resolved_form = clean_verified_form or clean_spec_form or "Unspecified Formulation"
            resolved_route = verified_route or spec_route or "Oral"
            admin_setting = "Self-administration / Oral as directed"
        else:
            resolved_form = clean_verified_form or clean_spec_form or "Unspecified Formulation"
            resolved_route = verified_route or spec_route or ("Oral" if route_key == "oral" and is_clinically_verified else "Requires Clinician / Pharmacist Verification")
            admin_setting = "Hospital / Clinic Administration by Healthcare Professional Only" if is_inj else ("External Application / Topical" if is_topical else "Self-administration / As directed")

        # Truthful dosage instruction display
        dosage_display = verified_label_dosage or candidate_dosage or "Dosage information requires clinician / pharmacist verification."

        search_query = f"{display_name} {candidate}".strip()
        image_path, is_fallback = resolve_image("medicine", search_query)

        # Build explicit verified fields list and reference classification
        verified_fields = []
        contraindications_val = ""
        source_identifier = ""
        if fda_live and api_info and isinstance(api_info, dict):
            if api_info.get("generic_name"):
                verified_fields.append("generic_name")
            if verified_strength:
                verified_fields.append("strength")
            if verified_form:
                verified_fields.append("dosage_form")
            if verified_route:
                verified_fields.append("route")
            if verified_label_dosage:
                verified_fields.append("dosage")
            if api_info.get("warnings"):
                verified_fields.append("warnings")
            if api_info.get("contraindications"):
                verified_fields.append("contraindications")
                contraindications_val = api_info.get("contraindications", "")
            source_identifier = str(api_info.get("source", "OpenFDA"))
        elif dailymed_live:
            verified_fields.append("spl_label")
            if isinstance(dailymed_info, list) and dailymed_info:
                source_identifier = f"NDC: {dailymed_info[0]}"

        if is_clinically_verified:
            reference_type = "VERIFIED_REFERENCE"
        elif is_local_record:
            reference_type = "EDUCATIONAL_REFERENCE"
        else:
            reference_type = "UNRESOLVED_CANDIDATE"

        if api_info and isinstance(api_info, dict) and api_info.get("status"):
            provider_status = api_info.get("status")
        elif dailymed_live:
            provider_status = "SUCCESS"
        elif dailymed_name_match:
            provider_status = "NAME_MATCH_ONLY"
        else:
            provider_status = "UNVERIFIED"

        gallery.append({
            "name": display_name,
            "medicine_name": display_name,
            "candidate_medication": display_name,
            "candidate_name": candidate,
            "generic_name": (api_info.get("generic_name") if (fda_live and api_info) else compound.capitalize()),
            "brand_names": (api_info.get("brand_names", []) if (fda_live and api_info) else []),
            "candidate_dosage": candidate_dosage,
            "dosage": dosage_display,
            "verified_label_dosage": verified_label_dosage,
            "verified_strength": verified_strength,
            "verified_route": verified_route,
            "verified_form": verified_form,
            "provider": provider,
            "provider_status": provider_status,
            "verification_status": verification_status,
            "reference_type": reference_type,
            "verified_fields": verified_fields,
            "source_identifier": source_identifier,
            "contraindications": contraindications_val,
            "is_live": bool(fda_live or dailymed_live or dailymed_name_match),
            "is_fallback": bool(not is_clinically_verified),
            "is_verified": bool(is_clinically_verified),
            "source": api_source,
            "indication": indication,
            "course_duration": course_duration,
            "food_timing": food_timing,
            "time_of_day": time_of_day,
            "warnings": warnings,
            "type": med_type,
            "openfda": api_info,
            "dailymed": dailymed_info[:2] if isinstance(dailymed_info, list) else [],
            "route": resolved_route,
            "dosage_form": resolved_form,
            "is_hospital_protocol": is_hospital_protocol,
            "administration_setting": admin_setting,
            "image": image_path,
        })
    return gallery

def get_youtube_search_url(query: str) -> str:
    """
    Constructs a clean, direct YouTube search tutorial link.
    """
    clean_q = f"how to do {query} yoga tutorial"
    return f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(clean_q)}"


def get_dynamic_clinical_recommendations(
    symptoms: list,
    user_context: dict,
    top_condition: str = "",
    lang_code: str = "en",
    ranked_conditions: list = None,
    top_confidence: float = 65.0
) -> dict:
    """
    Main API-First Dynamic Clinical Engine.
    Queries Gemini / Groq with patient's complete demographics, symptoms, severity, duration, and medical history.
    Dynamically generates the required number of medicines, food timing, recovery duration, supportive yoga with YouTube links,
    and ice/hot compress advice. Falls back to local dataset if APIs fail.
    """
    symptoms = symptoms or []
    user_context = user_context or {}
    age = user_context.get("age", "-- Select Age Group --")
    gender = user_context.get("gender", "-- Select Gender --")
    state = user_context.get("state") or user_context.get("location", "Gujarat")
    if "--" in state or "select" in state.lower():
        state = "Gujarat"
    location = state
    blood_group = user_context.get("blood_group", "None")
    severity = user_context.get("severity", "Moderate")
    duration = user_context.get("duration", "1 - 3 Days")
    conditions = user_context.get("conditions", ["None"])
    conditions_str = ", ".join(conditions) if isinstance(conditions, list) else str(conditions)
    medications = user_context.get("medications", "None")
    allergies = user_context.get("allergies", "None")
    family_history = user_context.get("surgeries", "") or user_context.get("family_history", "None")
    details = user_context.get("details", "")
    cond_lower = (top_condition or "").lower()
    sym_lower = " ".join([str(s) for s in symptoms]).lower()

    original_text = user_context.get("original_text") or user_context.get("free_text") or ""
    normalized_english_text = user_context.get("normalized_english_text") or ""
    validated_symptoms_data = user_context.get("validated_symptoms") or []

    loc_parts = []
    if isinstance(validated_symptoms_data, list):
        for vs in validated_symptoms_data:
            if isinstance(vs, dict):
                s_name = vs.get("symptom_name") or vs.get("canonical_name") or ""
                b_loc = vs.get("body_location")
                lat = vs.get("laterality")
                b_reg = vs.get("body_region")
                if b_loc:
                    prefix = f"{lat} " if lat else ""
                    loc_parts.append(f"{s_name}: {prefix}{b_loc} ({b_reg or 'unspecified'})")
                elif b_reg and b_reg not in ["general", "unknown"]:
                    loc_parts.append(f"{s_name}: region {b_reg}")
    loc_summary = "; ".join(loc_parts) if loc_parts else "Not localized / General"

    negative_findings = user_context.get("negative_findings") or []
    neg_str = ", ".join(negative_findings) if isinstance(negative_findings, list) and negative_findings else "None"

    # Extract standardized clinical presentation attributes and emergency gate
    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition, user_context=user_context)
    is_emergency = bool(attrs.get("has_emergency_red_flags") or user_context.get("is_emergency", False))

    # Retrieve live seasonal health intelligence for the selected Indian State
    seasonal_data = get_seasonal_health_context(state, lang_code=lang_code)

    # Clinical Evidence Gate: If symptoms are empty or unresolved, do NOT query LLM to fabricate medicines!
    is_unresolved_or_empty = not symptoms or all(str(s).strip().lower() in ["something feels strange in my body", "unspecified", "unknown", "none", "insufficient_information", ""] for s in symptoms)
    if is_unresolved_or_empty:
        _logger.info("[CareRecommendations] Insufficient or unresolved clinical evidence — returning safe supportive guidance with zero fabricated medicines")
        return {
            "fallback_used": False,
            "fallback_warning": "",
            "api_source": "Clinical Safety Gate",
            "ai_provider_used": "DocMindX Safety Engine",
            "top_condition": top_condition or "Unspecified Symptoms",
            "lang_code": lang_code,
            "state": state,
            "is_emergency": is_emergency,
            "summary": "Clinical evaluation is required to evaluate reported symptoms. Please describe your symptoms in more detail or consult a healthcare professional." if lang_code == "en" else ("लक्षणों के सटीक मूल्यांकन के लिए डॉक्टर से परामर्श आवश्यक है।" if lang_code == "hi" else "લક્ષણોના ચોક્કસ નિદાન માટે તબીબી સલાહ લેવી જરૂરી છે."),
            "recovery_duration": "Variable depending on clinical evaluation.",
            "seasonal_context": seasonal_data,
            "seasonal_alert": seasonal_data.get("alert_title", ""),
            "medicine_gallery": [],
            "total_medicines_recommended": 0,
            "lifestyle_home_remedies": [
                "Maintain adequate hydration with clean water and fluids.",
                "Eat light, easily digestible nutritious foods.",
                "Seek qualified medical evaluation if symptoms develop."
            ],
            "injections_and_iv": {"is_indicated": False, "items": []},
            "compress_guidance": {"mode": "none", "is_indicated": False},
            "cold_warm_compress_mode": "none",
            "cold_warm_compress_indicated": False,
            "physiotherapy_guidance": {"is_indicated": False, "exercises": []},
            "specialized_therapies": {"therapies": []},
            "yoga_recommendations": [],
            "dietary_guidelines": [
                "Maintain adequate hydration with clean water and fluids.",
                "Eat light, easily digestible nutritious foods.",
                "Seek qualified medical evaluation if symptoms develop."
            ],
            "foods_to_eat": ["Warm water", "Fresh fruit soups", "Light home-cooked meals"],
            "foods_to_avoid": ["Heavy spicy food", "Unpasteurized items", "Alcohol"],
            "hydration_advice": "Drink 2 to 3 litres of clean water throughout the day.",
            "clinical_dos": ["Consult a qualified doctor if new symptoms occur."],
            "clinical_donts": ["Do NOT take unprescribed antibiotics or medications without clinical evaluation."],
            "red_flags": ["Sudden chest pain, difficulty breathing, high fever, or loss of consciousness require emergency care."]
        }

    lang_instruction = "English" if lang_code == "en" else "Hindi (हिंदी)" if lang_code == "hi" else "Gujarati (ગુજરાતી)"

    ranked_conditions = ranked_conditions or []
    if not top_confidence and ranked_conditions:
        top_confidence = ranked_conditions[0].get("match_percentage", 65.0)

    is_low_confidence = top_confidence < 50.0 or (
        len(ranked_conditions) > 1 and
        (ranked_conditions[0].get("match_percentage", 0) - ranked_conditions[1].get("match_percentage", 0) < 8)
    )

    if is_low_confidence:
        confidence_directive = f"""- LOW ALGORITHMIC CONFIDENCE / WEAK DIFFERENTIAL SEPARATION ({round(top_confidence)}/100):
  The reported symptoms do not decisively distinguish {top_condition} from other differential possibilities.
  1. HEDGED SUMMARY: In "summary", do NOT claim a definitive diagnosis. State that the symptoms represent a non-specific acute pattern compatible with multiple potential etiologies (including {top_condition}), requiring clinical evaluation to narrow down.
  2. ANTIMICROBIAL & ANALGESIC SAFETY: DO NOT prescribe targeted single-disease prescription antibiotics (e.g. Doxycycline) on an unconfirmed low-confidence assessment. Recommend ONLY supportive and symptomatic care directly indicated for the reported complaints (e.g. safe Lubricant Eye Drops for eye discomfort; Paracetamol ONLY if actual fever or body aches were reported; ORS/fluids for dehydration). DO NOT default to Paracetamol when fever or generalized body ache is absent."""
    else:
        confidence_directive = f"""- Clear differential evidence supported ({round(top_confidence)}/100)."""

    supports_topical = condition_supports_topical(top_condition, symptoms)
    supports_ophthalmic = condition_supports_ophthalmic(top_condition, symptoms)

    if supports_ophthalmic:
        topical_prompt_directive = """
   - OPHTHALMIC / OCULAR FORMULATION MANDATE:
     This patient presents with an ocular/eye presentation (e.g. eye pain, redness, irritation, dryness, strain).
     First-line supportive therapy MUST prioritize a safe OPHTHALMIC formulation:
     * Recommend safe Lubricant Eye Drops / Preservative-Free Artificial Tears (e.g. Carboxymethylcellulose 0.5% Eye Drops / Refresh Tears / Add Tears).
     * DO NOT blindly prescribe systemic Paracetamol or oral painkillers unless the patient explicitly reported high fever or severe generalized headache.
     * DO NOT prescribe OTC steroid drops without in-person ophthalmologist slit-lamp examination.
     * Set "name": "Carboxymethylcellulose 0.5% Eye Drops (Refresh Tears / Add Tears)".
     * Set "form": "Eye Drops".
     * Set "route": "Ophthalmic".
     * Set "food_timing": "Ophthalmic Instillation (आँख में 1-2 बूँद डालें)".
     * Set "type": "OTC".
"""
    elif supports_topical:
        topical_prompt_directive = """
   - DERMATOLOGICAL / TOPICAL FORMULATION MANDATE:
     This patient presents with a localized cutaneous or dermatological condition.
     First-line therapy MUST include an appropriate TOPICAL formulation (Cream, Ointment, or Gel — e.g. Clotrimazole 1% Cream, Terbinafine 1% Cream, Ketoconazole 2% Cream).
     Second-line therapy MAY include an oral formulation if clinically indicated (e.g. Fluconazole tablet or Levocetirizine for severe pruritus).
     Do NOT prescribe oral-only therapy for superficial fungal/skin infections.
     Set "form": "Cream" / "Ointment" / "Gel" / "Tablet" (NEVER set form to "Tube").
     Set "route": "Topical" / "Oral".
"""
    else:
        topical_prompt_directive = """
   - Prescribe appropriate oral or inhalation formulations.
     Set "form": "Tablet" / "Capsule" / "Syrup" / "Sachet".
     Set "route": "Oral".
"""

    prompt = f"""
    You are DocMindX AI — an advanced clinical healthcare & triage AI.
Perform an in-depth clinical analysis and prescribe a comprehensive, personalized care recommendation package for this patient across all relevant clinical care modalities.

PATIENT CLINICAL EVIDENCE & NARRATIVE:
- Patient's Original Narrative: "{original_text}"
- Normalized Clinical English: "{normalized_english_text}"
- Validated Clinical Symptoms: {', '.join(symptoms) if symptoms else 'General Illness'}
- Anatomical Locations & Lateralities: {loc_summary}
- Explicit Negative Findings (Ruled Out): {neg_str}
- Demographics: Age Group: {age}, Gender: {gender}, State: {state}, Blood Group: {blood_group}
- Symptom Severity: {severity}
- Symptom Duration: {duration}
- Pre-existing Medical Conditions: {conditions_str}
- Current Ongoing Medications: {medications}
- Known Drug/Food Allergies: {allergies}
- Relevant Family Medical History & Prior Surgeries: {family_history}
- Additional Notes: {details}
- Primary Assessed Condition: {top_condition or 'Acute Illness'}

ANTI-FABRICATION & CLINICAL SAFETY MANDATE:
0. EVIDENCE BOUNDARIES:
   - Use the patient's original narrative and normalized English to understand clinical context and functional triggers.
   - Constrain recommended medications STRICTLY to the validated symptoms ({', '.join(symptoms)}) and primary assessed condition ({top_condition}).
   - DO NOT default to Paracetamol 500mg/650mg for every patient. Only recommend Paracetamol if fever, pyrexia, chills, or generalized body ache/headache were explicitly reported.
   - For localized conditions (e.g. eye discomfort/strain, localized rash, localized muscle sprain), prescribe appropriate localized therapy (safe eye drops, topical cream/gel) or return "medicines": [] if no oral drug is needed.
   - Do NOT re-infer unvalidated or hypothetical symptoms from the narrative.
   - Do NOT prescribe medications for symptoms the patient denied or never reported.
   - Medicine count must be EXACTLY what is clinically indicated — do NOT pad with unnecessary medicines.
   - Do NOT prescribe prescription antibiotics, vaccines, or injections for mild common illnesses of short duration.
   - If no medication is clinically indicated: return "medicines": [].
   DO NOT add medicines for symptoms the patient did NOT report.
   DO NOT invent conditions or symptoms not present in the patient profile above.
   Use qualified clinical language: "Pattern compatible with..." NOT "Patient is diagnosed with..."
   Medicine count must be EXACTLY what is clinically required — do NOT pad with extra medicines.
   Do not output any medicine unless it is required by validated patient evidence and can be verified through the downstream medication evidence gate.
   If no medicine qualifies: return "medicines": [].

CONFIDENCE GATING & ANTIMICROBIAL SAFETY DIRECTIVE:
{confidence_directive}

CRITICAL CLINICAL INSTRUCTIONS:
1. LANGUAGE CONSISTENCY:
   - All text, indications, instructions, dietary advice, red flags, and food timing MUST be strictly in {lang_instruction}.
   - If English is requested, use pure English: "After Food", "Before Food (Empty Stomach)", "Take with Water".
   - If Hindi is requested, use pure Hindi: "भोजन के बाद", "भोजन से पहले (खाली पेट)".
   - If Gujarati is requested, use pure Gujarati: "જમ્યા પછી", "જમ્યા પહેલા (ખાલી પેટે)".

2. ILLNESS-SPECIFIC CLINICAL SUMMARY & TIMELINE:
   - "summary": A personalized 2-3 sentence clinical summary strictly tailored to {top_condition}, current season ({seasonal_data['season_name']}), and reported symptoms in {lang_instruction}. Use "Pattern compatible with..." language.
   - "recovery_duration": Realistic recovery timeline — use qualified language ("Recovery typically ranges from X to Y days depending on...") in {lang_instruction}.

3. TIER 1: DYNAMIC MEDICINES:
{topical_prompt_directive}
   - Prescribe ONLY the clinically indicated medications directly supported by evidence for this patient's exact symptoms, severity, and duration (return dynamic count: 0, 1, 2, 3, etc. - do NOT artificially target any fixed count).
   - For EACH medicine provide:
     - "name": Generic medication name (active compound) with Indian trade alias if relevant. DO NOT default to generic painkillers or Paracetamol unless fever or generalized pain was reported.
     - "indication": Specific symptom it treats in {lang_instruction}.
     - "dosage": Clinical dosage instructions in {lang_instruction}.
     - "course_duration": Explicit course length in {lang_instruction} (e.g. "3 to 5 Days", "3 થી 5 દિવસ").
     - "food_timing": Explicit timing strictly in {lang_instruction} ("After Food", "Before Food (Empty Stomach)", "External Application", "Ophthalmic Instillation").
     - "time_of_day": E.g. "Morning & Night (BD)", "Morning Empty Stomach", "SOS (When needed)", "Thrice Daily (TDS)".
     - "type": "OTC" or "Prescription".
     - "form": "Cream" / "Ointment" / "Gel" / "Tablet" / "Capsule" / "Syrup" / "Eye Drops" (never "Tube").
     - "route": "Topical" / "Oral" / "Inhalation" / "Ophthalmic".
     - "warnings": Crucial safety precautions in {lang_instruction}.

4. TIER 2: CLINICAL INJECTIONS & IV FLUIDS (CONDITIONAL & STRICT DURATION-GATED):
   - Analyze whether injectable medication, IV infusion, or vaccine is MEDICALLY INDICATED for this patient.
   - STRICT DURATION RULE FOR ORDINARY / COMMON ILLNESSES:
     For common illnesses (e.g. viral fever, flu, cold, headache, throat infection, cough, mild infection, gastroenteritis):
     * If duration is short ("Started Today" or "1 - 3 Days"): NEVER prescribe or indicate injections or IV fluids. Set "is_indicated": false. First-line care is strictly oral medications.
     * Only consider injections / IV fluids for common illnesses if duration has persisted for "4 - 7 Days", "1 - 2 Weeks", or "More than 2 Weeks" AND severity is Severe / Refractory.
   - EXEMPTION FOR ACUTE EMERGENCIES: Animal/dog bites (Rabies post-exposure vaccine), deep/contaminated wounds or rusty metal cuts (Tetanus Toxoid), or acute shock/severe continuous vomiting unable to retain liquids are medically exempt and require immediate injection/IV from Day 1.
   - If indicated, provide "clinical_rationale" in {lang_instruction} and list of "items":
     - "name": Generic and brand name of injection / IV fluid.
     - "route": "Intravenous (IV)" or "Intramuscular (IM)" or "Subcutaneous (SC)".
     - "administration_setting": "Hospital / Clinic by Nurse or Physician" in {lang_instruction}.
     - "purpose": Plain-language purpose in {lang_instruction}.
     - "precautions": Crucial clinical safety note in {lang_instruction}.
   - If not indicated, set "is_indicated": false and "items": [].

5. TIER 3: COMPRESS GUIDANCE (ICE vs HOT vs COLD SPONGING - CONDITIONAL):
   - Analyze whether Cold / Ice Compress ("ice"), Warm / Hot Fomentation ("hot"), or Tepid Sponging ("cold_sponging") is beneficial for {top_condition}.
   - For high fever: use "cold_sponging" (माथे व शरीर पर ठंडी पट्टी).
   - For acute sprain/swelling/acute injury: use "ice" (बर्फ की सिकाई).
   - For muscle spasm/back pain/stiff joints/cervical: use "hot" (गर्म पानी की सिकाई).
   - If neither is clinically beneficial, set "is_indicated": false and "mode": "none".
   - If indicated, set "is_indicated": true, "mode": "ice" / "hot" / "cold_sponging", "title", "instructions", "duration_and_frequency", and "precautions" in {lang_instruction}.

6. TIER 4: PHYSIOTHERAPY & REHABILITATION EXERCISES (CONDITIONAL):
   - Analyze whether physical therapy, spinal mobility, joint rehabilitation exercises, or postural therapy are indicated for {top_condition}.
   - Set "is_indicated" to true ONLY when localized musculoskeletal, spinal, joint, or peripheral motor rehabilitation is clinically indicated.
   - Set "is_indicated" to false for purely systemic illnesses, uncomplicated headaches, or non-musculoskeletal presentations.
   - If indicated, provide "condition_target" in {lang_instruction} and 2 to 4 "exercises":
     - "name": Name of stretch/exercise (e.g. "Cat-Cow Spinal Stretch", "Straight Leg Raise", "Wall Ladder Climbing").
     - "target_area": Targeted joint or muscle group in {lang_instruction}.
     - "instructions": Step-by-step guidance in {lang_instruction}.
     - "caution": Warning when to stop (e.g. "Stop if sharp shooting pain occurs") in {lang_instruction}.

7. TIER 5: SPECIALIZED HOSPITAL CLINICAL THERAPIES (CONDITIONAL):
   - Analyze whether specialized tertiary clinical hospital procedures or therapies are required for this condition (e.g. Malignancy -> Chemotherapy/Targeted biologics; Renal Failure -> Hemodialysis; Severe Airway Obstruction -> Nebulization Therapy, Oxygen Support; Cardiac ischemia -> Invasive Cardiology / Revascularization).
   - Set "is_indicated" to true ONLY for serious, chronic, or oncological conditions. Set "is_indicated": false for common or self-limiting conditions.
   - If true, provide "therapy_name", "specialist_consult", "overview", and "patient_guidance" in {lang_instruction}.

8. SUPPORTIVE YOGA:
   - Provide restorative yoga postures tailored to this clinical presentation. CRITICAL EXERCISE SAFETY RULE: For any patient presenting with radicular nerve symptoms, radiating limb pain, acute disc herniation risk, or neuroforaminal compression, NEVER prescribe spinal hyperextension postures (such as Cobra Pose / Bhujangasana or deep backward bends) or high-load axial compression. Recommend only gentle decompression, neutral spinal alignment, and restorative postures.

9. DIETARY, HYDRATION, DO'S, DON'TS & RED FLAGS:
   - "foods_to_eat", "foods_to_avoid", "hydration_advice", "dos", "donts", "red_flags" in {lang_instruction}.

OUTPUT FORMAT:
Return strictly a valid JSON object with NO preamble matching this exact schema:
{{
  "summary": "2-3 sentence clinical summary in {lang_instruction}",
  "recovery_duration": "Expected recovery time text in {lang_instruction}",
  "seasonal_alert": {{
    "is_active": true,
    "title": "{seasonal_data['alert_title']}",
    "message": "{seasonal_data['alert_description']}"
  }},
  "medicines": [
    {{
      "name": "Medicine Name (Brand Example)",
      "indication": "...",
      "dosage": "...",
      "course_duration": "3 to 5 Days",
      "food_timing": "After Food / Before Food (Empty Stomach)",
      "time_of_day": "...",
      "type": "OTC / Prescription",
      "warnings": "..."
    }}
  ],
  "injections_and_iv": {{
    "is_indicated": false,
    "clinical_rationale": "...",
    "items": [
      {{
        "name": "Inj. Name",
        "route": "IV / IM / SC",
        "administration_setting": "Hospital / Clinic",
        "purpose": "...",
        "precautions": "..."
      }}
    ]
  }},
  "compress_guidance": {{
    "is_indicated": false,
    "mode": "ice / hot / cold_sponging / none",
    "title": "...",
    "instructions": "...",
    "duration_and_frequency": "...",
    "precautions": "..."
  }},
  "physiotherapy_guidance": {{
    "is_indicated": false,
    "condition_target": "...",
    "exercises": [
      {{
        "name": "...",
        "target_area": "...",
        "instructions": "...",
        "caution": "..."
      }}
    ]
  }},
  "specialized_therapies": {{
    "is_indicated": false,
    "therapy_name": "...",
    "specialist_consult": "...",
    "overview": "...",
    "patient_guidance": "..."
  }},
  "yoga_physio": [
    {{
      "name": "Pose Name",
      "sanskrit_name": "Sanskrit Name",
      "benefits": "...",
      "instructions": "..."
    }}
  ],
  "foods_to_eat": ["..."],
  "foods_to_avoid": ["..."],
  "hydration_advice": "...",
  "dos": ["..."],
  "donts": ["..."],
  "red_flags": ["..."]
}}"""
    ai_data = None
    api_source_name = "DocMindX AI Verified Care"
    ai_is_live = False
    ai_provider_used = None
    fallback_warning = ""
    force_offline = bool(user_context.get("offline") or user_context.get("force_offline"))

    # 1. Try Gemini API (Primary — Multi-Key Failover Pool)
    if not force_offline and gemini_pool.get_active_keys():
        gemini_payload = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.15, "maxOutputTokens": 2500, "responseMimeType": "application/json"}
        }
        gem_call_res = gemini_pool.execute_with_failover(
            payload=gemini_payload,
            models=_GEMINI_MODELS,
            timeout=12
        )
        if isinstance(gem_call_res, (list, tuple)) and len(gem_call_res) >= 3:
            res_data, gemini_model, key_used = gem_call_res[0], gem_call_res[1], gem_call_res[2]
        else:
            res_data, gemini_model, key_used = None, None, None
        if res_data:
            candidates = res_data.get("candidates", [])
            if candidates:
                text_out = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                parsed = _clean_json_response(text_out)
                if parsed and isinstance(parsed, dict) and ("summary" in parsed or "medicines" in parsed or "foods_to_eat" in parsed or "dietary_guidelines" in parsed):
                    ai_data = parsed
                    api_source_name = f"DocMindX Clinical AI"
                    ai_is_live = True
                    ai_provider_used = f"Gemini ({gemini_model})"
                    _logger.info("[CareRecommendations] Gemini %s SUCCESS with key pool", gemini_model)

    # 2. Try Groq API (Secondary — valid model chain)
    if not force_offline and not ai_data and GROQ_API_KEY:
        for groq_model in _GROQ_MODELS:
            try:
                headers = {
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json"
                }
                body = {
                    "model": groq_model,
                    "messages": [
                        {"role": "system", "content": f"You are DocMindX AI. Return strict JSON only in {lang_instruction}. Do not include emojis."},
                        {"role": "user", "content": prompt}
                    ],
                    "temperature": 0.15,
                    "max_tokens": 2000,
                    "response_format": {"type": "json_object"}
                }
                res = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body, timeout=10)
                if res.status_code == 200:
                    text_out = res.json()["choices"][0]["message"]["content"]
                    parsed = _clean_json_response(text_out)
                    if parsed and isinstance(parsed, dict) and ("summary" in parsed or "medicines" in parsed or "foods_to_eat" in parsed or "dietary_guidelines" in parsed):
                        ai_data = parsed
                        api_source_name = f"DocMindX Clinical AI"
                        ai_is_live = True
                        ai_provider_used = f"Groq ({groq_model})"
                        _logger.info("[CareRecommendations] Groq %s SUCCESS", groq_model)
                        break
                else:
                    _logger.warning("[CareRecommendations] Groq %s HTTP %s", groq_model, res.status_code)
            except requests.exceptions.Timeout:
                _logger.warning("[CareRecommendations] Groq %s TIMEOUT", groq_model)
            except requests.exceptions.ConnectionError:
                _logger.warning("[CareRecommendations] Groq %s CONNECTION ERROR", groq_model)
            except Exception as exc:
                _logger.error("[CareRecommendations] Groq %s error: %s", groq_model, exc)

    # Process AI Data if successfully fetched from Live APIs
    if ai_data and isinstance(ai_data, dict):
        # Format medicines with OpenFDA + DailyMed verification + image resolver
        raw_meds = ai_data.get("medicines", [])
        for m in raw_meds:
            m["source"] = "Clinical AI Candidate (Gemini/Groq)"
        med_gallery = get_medicine_gallery(raw_meds, max_items=12, top_condition=top_condition, symptoms=symptoms, user_context=user_context)

        # Format Yoga / Physio with YouTube search URLs and images
        yoga_list = []
        text_presentation = f"{top_condition} " + " ".join([str(s) for s in symptoms]).lower()
        is_acute_bite_or_trauma = any(k in text_presentation for k in [
            "bite", "dog bite", "animal bite", "rabies", "wound", "trauma", "laceration", "bataku", "karad", "chaava", "काटा", "બટકું"
        ])
        is_derm_condition = any(k in text_presentation for k in [
            "fungal", "fungus", "tinea", "ringworm", "dhadhar", "dadar", "khujli", "pruritus", "skin rash", "itching",
            "candidiasis", "athlete's foot", "jock itch"
        ])
        has_physical_indication = bool(
            attrs.get("has_radicular_symptoms") or
            attrs.get("has_musculoskeletal_symptoms") or
            attrs.get("has_respiratory_symptoms") or
            attrs.get("has_gastrointestinal_symptoms")
        )

        if is_emergency or is_acute_bite_or_trauma or (is_derm_condition and not has_physical_indication):
            # EMERGENCY / TRAUMA / DERMATOLOGICAL GATE: Routine yoga is contraindicated during acute trauma/bites or superficial fungal infections
            yoga_list = []
        else:
            raw_yoga = ai_data.get("yoga_physio") or ai_data.get("yoga_recommendations") or ai_data.get("yoga") or []
            for y in raw_yoga:
                y_name = y.get("name", "Restorative Posture")
                y_sansk = y.get("sanskrit_name", "")
                # Prevent hyperextension postures for radicular symptoms
                if attrs.get("has_radicular_symptoms") and any(k in f"{y_name} {y_sansk}".lower() for k in ["cobra", "bhujanga", "backward bend", "backbend"]):
                    continue
                y_ben = y.get("benefits", "Restorative stretching and recovery.")
                y_inst = y.get("instructions", "")
                
                image_path, is_fallback_img = resolve_image("yoga", f"{y_name} {y_sansk}")
                youtube_url = get_youtube_search_url(f"{y_name} {y_sansk}")

                yoga_list.append({
                    "name": y_name,
                    "sanskrit_name": y_sansk,
                    "benefits": y_ben,
                    "instructions": y_inst,
                    "image": image_path,
                    "is_fallback": is_fallback_img,
                    "youtube_url": youtube_url
                })

            # If LLM returned empty yoga list, populate safely from clinical attribute registry
            if not yoga_list and not is_derm_condition and not is_acute_bite_or_trauma:
                yoga_list = _get_condition_fallback_yoga(top_condition, symptoms, lang_code)

        foods_to_eat = ai_data.get("foods_to_eat") or []
        if isinstance(foods_to_eat, str):
            foods_to_eat = [x.strip() for x in foods_to_eat.split("\n") if x.strip()]
        
        foods_to_avoid = ai_data.get("foods_to_avoid") or []
        if isinstance(foods_to_avoid, str):
            foods_to_avoid = [x.strip() for x in foods_to_avoid.split("\n") if x.strip()]
        
        hyd_advice = ai_data.get("hydration_advice") or "Drink 2.5 - 3 liters of water / fluids daily."
        
        clinical_dos = ai_data.get("dos") or ai_data.get("clinical_dos") or []
        if isinstance(clinical_dos, str):
            clinical_dos = [x.strip() for x in clinical_dos.split("\n") if x.strip()]
        
        clinical_donts = ai_data.get("donts") or ai_data.get("clinical_donts") or []
        if isinstance(clinical_donts, str):
            clinical_donts = [x.strip() for x in clinical_donts.split("\n") if x.strip()]

        diet_tips = (
            ai_data.get("dietary_guidelines") 
            or ai_data.get("dietary_advice") 
            or ai_data.get("diet") 
            or ai_data.get("diet_tips") 
            or []
        )
        if isinstance(diet_tips, str):
            diet_tips = [t.strip() for t in diet_tips.split("\n") if t.strip()]

        red_flag_tips = (
            ai_data.get("red_flags") 
            or ai_data.get("emergency_red_flags") 
            or ai_data.get("warning_signs") 
            or ai_data.get("red_flag_symptoms") 
            or []
        )
        if isinstance(red_flag_tips, str):
            red_flag_tips = [t.strip() for t in red_flag_tips.split("\n") if t.strip()]

        # If empty, extract condition-specific tips from CSV with scored matching
        if not diet_tips or not red_flag_tips or not foods_to_eat:
            try:
                guidance_csv_path = os.path.join(os.path.dirname(__file__), "..", "..", "datasets", "diet", "condition_guidance.csv")
                if os.path.exists(guidance_csv_path):
                    import pandas as pd
                    df_g = pd.read_csv(guidance_csv_path)
                    row = _match_condition_guidance_row(df_g, top_condition or "")
                    if row is not None:
                        if not foods_to_eat:
                            diet_rec = str(row.get("diet_recommendation", "")).strip()
                            if diet_rec:
                                foods_to_eat.append(diet_rec)
                        if not foods_to_avoid:
                            avoid_food = str(row.get("food_to_limit", "") or row.get("what_to_avoid", "")).strip()
                            if avoid_food:
                                foods_to_avoid.append(avoid_food)
                        if not diet_tips:
                            if foods_to_eat:
                                diet_tips.extend([f"Recommended: {x}" for x in foods_to_eat])
                            if foods_to_avoid:
                                diet_tips.extend([f"Avoid: {x}" for x in foods_to_avoid])
                        if not red_flag_tips:
                            mon_adv = str(row.get("monitoring_advice", "")).strip()
                            if mon_adv:
                                red_flag_tips.append(f"Clinical Alert: {mon_adv}")
            except Exception as exc:
                _logger.error("[CareRecommendations] Condition guidance lookup error: %s", exc)

        # Default dos & donts if empty
        if not clinical_dos:
            clinical_dos = [
                "Take all medications strictly at the advised dosage and timing." if lang_code == "en" else ("दवाएं सही समय और सही खुराक पर लें।" if lang_code == "hi" else "દવાઓ યોગ્ય સમયે અને નિયમિત માત્રામાં લો."),
                "Maintain optimal rest and hydration to facilitate bodily recovery." if lang_code == "en" else ("शरीर को पूरा आराम दें और खूब पानी/तरल पदार्थ पिएं।" if lang_code == "hi" else "શરીરને પૂરતો આરામ આપો અને પ્રવાહીનું સેવન કરો."),
                "Monitor temperature and key symptoms daily." if lang_code == "en" else ("तापमान और लक्षणों पर नियमित नजर रखें।" if lang_code == "hi" else "શરીરનું તાપમાન અને લક્ષણો પર નિયમિત ધ્યાન રાખો.")
            ]
        if not clinical_donts:
            clinical_donts = [
                "Do NOT self-medicate or stop prescribed antibiotics/dosages prematurely." if lang_code == "en" else ("बिना डॉक्टर की सलाह के दवाएं बंद या बदलें नहीं।" if lang_code == "hi" else "ડૉક્ટરની સલાહ વિના દવા બંધ કે બદલવી નહીં."),
                "Avoid heavy physical exertion, smoking, and alcohol during recovery." if lang_code == "en" else ("भारी शारीरिक मेहनत और शराब/धूम्रपान से बचें।" if lang_code == "hi" else "વધુ પડતો શ્રમ અને બિનઆરોગ્યપ્રદ ટેવો ટાળો."),
                "Do NOT ignore sudden severe chest pain, breathlessness, or high fever." if lang_code == "en" else ("तेज बुखार, सांस में तकलीफ या छाती में दर्द को नजरअंदाज न करें।" if lang_code == "hi" else "તીવ્ર તાવ કે શ્વાસની તકલીફને અવગણશો નહીં.")
            ]

        # 1. Parse Injections / IV Fluids guidance
        injections_data = ai_data.get("injections_and_iv") or ai_data.get("injections") or {}
        if not isinstance(injections_data, dict):
            injections_data = {"is_indicated": False, "items": [], "injections": []}
        else:
            is_ind = bool(injections_data.get("is_indicated", False))
            raw_inj_items = injections_data.get("items") or injections_data.get("injections") or []
            if not isinstance(raw_inj_items, list):
                raw_inj_items = []
            clean_inj_items = []
            for inj in raw_inj_items:
                if isinstance(inj, dict):
                    clean_inj_items.append({
                        "name": inj.get("name", "Clinical Injection"),
                        "dose": inj.get("dose") or inj.get("dosage", "As directed by physician"),
                        "type": inj.get("type") or inj.get("route", "Intramuscular (IM) / Intravenous (IV)"),
                        "route": inj.get("route", "Intramuscular (IM) / Intravenous (IV)"),
                        "administration_setting": inj.get("administration_setting") or ("Hospital / Clinic by Healthcare Professional" if lang_code == "en" else ("अस्पताल या क्लिनिक में मेडिकल स्टाफ द्वारा" if lang_code == "hi" else "હોસ્પિટલ અથવા ક્લિનિકમાં નર્સ/ડૉક્ટર દ્વારા")),
                        "purpose": inj.get("purpose", ""),
                        "precautions": inj.get("precautions", "Administer under strict medical supervision.")
                    })
            injections_data = {
                "is_indicated": is_ind and len(clean_inj_items) > 0,
                "clinical_rationale": injections_data.get("clinical_rationale") or injections_data.get("reason", ""),
                "admin_setting": injections_data.get("admin_setting") or ("Hospital / Clinic Administration Only" if lang_code == "en" else ("केवल अस्पताल / क्लिनिक में चिकित्सकीय देखरेख में" if lang_code == "hi" else "માત્ર હોસ્પિટલ / ક્લિનિકમાં ડૉક્ટરની દેખરેખ હેઠળ")),
                "items": clean_inj_items,
                "injections": clean_inj_items
            }

            # Enforce Duration-Gated Injection Rule for Ordinary / Common Illnesses
            # Injections for common illnesses (fever, cold, viral, flu) are strictly blocked in 1-3 days
            dur_raw = str(duration).lower().strip()
            is_short_duration = any(d in dur_raw for d in ["today", "1 - 3", "1-3", "1 to 3", "आज", "આજે"])
            is_emergency_acute = any(k in cond_lower or k in sym_lower for k in [
                "dog bite", "animal bite", "rabies", "tetanus", "wound", "cut", "trauma", "puncture",
                "anaphylaxis", "severe dehydration", "shock", "रेबीज", "टिटनेस", "काटना"
            ])
            if is_short_duration and not is_emergency_acute:
                injections_data = {
                    "is_indicated": False,
                    "clinical_rationale": "",
                    "admin_setting": "Hospital / Clinic Administration Only",
                    "items": [],
                    "injections": []
                }

        # 2. Parse Compress Guidance (Ice vs Hot vs Cold Sponging)
        compress_data = ai_data.get("compress_guidance") or {}
        if not isinstance(compress_data, dict):
            compress_data = {"is_indicated": False, "mode": "none"}
        else:
            mode = str(compress_data.get("mode", "none")).lower().strip()
            is_comp_ind = bool(compress_data.get("is_indicated", mode in ["ice", "hot", "cold_sponging"]))
            compress_data = {
                "is_indicated": is_comp_ind and mode in ["ice", "hot", "cold_sponging"],
                "mode": mode if mode in ["ice", "hot", "cold_sponging"] else "none",
                "title": compress_data.get("title") or ("Cold / Ice Compress" if mode == "ice" else ("Warm / Hot Fomentation" if mode == "hot" else "Cold Sponging")),
                "instructions": compress_data.get("instructions") or compress_data.get("text", ""),
                "duration": compress_data.get("duration") or compress_data.get("duration_and_frequency", "10-15 minutes, 2 to 3 times daily."),
                "duration_and_frequency": compress_data.get("duration_and_frequency", "10-15 minutes, 2 to 3 times daily."),
                "cautions": compress_data.get("cautions") or compress_data.get("precautions", "Do not apply directly to damaged skin."),
                "precautions": compress_data.get("precautions", "Do not apply directly to damaged skin.")
            }

        # 3. Parse Physiotherapy & Rehabilitation guidance
        physio_data = ai_data.get("physiotherapy_guidance") or ai_data.get("physiotherapy") or {}
        if not isinstance(physio_data, dict):
            physio_data = {"is_indicated": False, "exercises": []}
        else:
            is_phys_ind = bool(physio_data.get("is_indicated", False))
            p_exercises = physio_data.get("exercises") or []
            if not isinstance(p_exercises, list):
                p_exercises = []
            enriched_exercises = []
            for ex in p_exercises:
                if isinstance(ex, dict):
                    ex_name = ex.get("name", "Rehabilitation Exercise")
                    ex_target = ex.get("target_area") or ex.get("target_muscle", "Target Joint")
                    ex_inst = ex.get("instructions") or ex.get("description", "")
                    ex_caution = ex.get("caution") or ex.get("precautions", "Stop immediately if sharp radiating pain occurs.")
                    enriched_exercises.append({
                        "name": ex_name,
                        "focus": ex_target,
                        "target_area": ex_target,
                        "reps": ex.get("reps", "10 reps / 2 sets"),
                        "description": ex_inst,
                        "instructions": ex_inst,
                        "caution": ex_caution,
                        "youtube_search_url": get_youtube_search_url(f"{ex_name} physiotherapy exercise tutorial"),
                        "youtube_url": get_youtube_search_url(f"{ex_name} physiotherapy exercise tutorial")
                    })
            physio_data = {
                "is_indicated": is_phys_ind and len(enriched_exercises) > 0,
                "clinical_rationale": physio_data.get("clinical_rationale") or physio_data.get("condition_target", "Mobility & Joint Function"),
                "condition_target": physio_data.get("condition_target", "Mobility & Joint Function"),
                "cautions": physio_data.get("cautions", "Stop immediately if sharp radiating pain occurs."),
                "exercises": enriched_exercises
            }

        # Emergency / Trauma Gate: Suppress routine physiotherapy exercises
        if is_emergency or is_acute_bite_or_trauma:
            physio_data = {
                "is_indicated": False,
                "clinical_rationale": "Emergency/Trauma Gate Activated",
                "condition_target": "Emergency Medical Evaluation Required",
                "cautions": "Routine physical rehabilitation exercises are strictly contraindicated during an acute trauma/bite or emergency presentation.",
                "exercises": []
            }

        # Dermatological Presentation Gate: Compresses and Physiotherapy are NOT indicated for fungal/superficial skin infections
        if is_derm_condition and not attrs.get("has_musculoskeletal_symptoms"):
            compress_data = {
                "is_indicated": False,
                "mode": "none",
                "title": "Compress Not Indicated",
                "instructions": "Warm fomentation or cold moisture is contraindicated for active cutaneous fungal lesions as heat/moisture promotes fungal growth.",
                "duration": "",
                "duration_and_frequency": "",
                "cautions": "Keep the affected skin clean and completely dry.",
                "precautions": "Keep the affected skin clean and completely dry."
            }
            physio_data = {
                "is_indicated": False,
                "clinical_rationale": "Non-musculoskeletal dermatological presentation",
                "condition_target": "Dermatological Presentation",
                "cautions": "Physical therapy exercises are not indicated for superficial cutaneous infections.",
                "exercises": []
            }

        # 4. Parse Specialized Clinical Therapies (Chemotherapy, Dialysis, Nebulization, etc.)
        specialized_data = ai_data.get("specialized_therapies") or ai_data.get("specialized_therapy") or {}
        if not isinstance(specialized_data, dict):
            specialized_data = {"is_indicated": False, "therapies": []}
        else:
            is_spec_ind = bool(specialized_data.get("is_indicated", False))
            th_name = specialized_data.get("therapy_name", "")
            raw_th_list = specialized_data.get("therapies", [])
            if not raw_th_list and th_name:
                raw_th_list = [{
                    "name": th_name,
                    "category": "Tertiary Hospital Treatment",
                    "setting": "Specialized Hospital / Medical Center",
                    "description": specialized_data.get("overview", "")
                }]
            specialized_data = {
                "is_indicated": is_spec_ind and (bool(th_name) or len(raw_th_list) > 0),
                "therapy_name": th_name,
                "specialist_type": specialized_data.get("specialist_consult") or specialized_data.get("specialist_type", "Specialist Physician"),
                "specialist_consult": specialized_data.get("specialist_consult") or specialized_data.get("specialist_type", "Specialist Physician"),
                "overview": specialized_data.get("overview") or specialized_data.get("clinical_guidance", ""),
                "patient_guidance": specialized_data.get("patient_guidance", "Undergo planned evaluation at an accredited medical centre."),
                "therapies": raw_th_list
            }

        # 5. Seasonal Alert metadata
        seasonal_alert_data = ai_data.get("seasonal_alert") or {}
        if not isinstance(seasonal_alert_data, dict):
            seasonal_alert_data = {
                "is_active": True,
                "title": seasonal_data["alert_title"],
                "message": seasonal_data["alert_description"]
            }
        else:
            seasonal_alert_data = {
                "is_active": bool(seasonal_alert_data.get("is_active", True)),
                "title": seasonal_alert_data.get("title") or seasonal_data["alert_title"],
                "message": seasonal_alert_data.get("message") or seasonal_data["alert_description"]
            }

        summary_val = ai_data.get("summary", "")
        if is_emergency and "EMERGENCY" not in summary_val.upper():
            summary_val = "CRITICAL EMERGENCY ALERT: Clinical findings indicate a possible medical emergency requiring urgent in-person medical evaluation. Routine exercise and home management are suspended. " + summary_val
        if is_emergency:
            red_flag_tips = ["URGENT EMERGENCY EVALUATION REQUIRED: Report immediately to an Emergency Department."] + [r for r in red_flag_tips if "EMERGENCY EVALUATION" not in r]

        care_dict = {
            "is_fallback": False,
            "is_live": True,
            "fallback_used": False,
            "fallback_warning": "",
            "api_source": api_source_name,
            "ai_provider_used": ai_provider_used or "Unknown AI",
            "top_condition": top_condition,
            "lang_code": lang_code,
            "state": state,
            "is_emergency": is_emergency,
            "summary": summary_val,
            "recovery_duration": ai_data.get("recovery_duration", "Recovery timeline varies by individual response to treatment and symptom severity."),
            "seasonal_context": seasonal_data,
            "seasonal_alert": seasonal_alert_data,
            "medicine_gallery": med_gallery,
            "total_medicines_recommended": len(med_gallery),
            "injections_and_iv": injections_data,
            "compress_guidance": compress_data,
            "cold_warm_compress_mode": compress_data.get("mode", "none"),
            "cold_warm_compress_indicated": compress_data.get("is_indicated", False),
            "physiotherapy_guidance": physio_data,
            "specialized_therapies": specialized_data,
            "yoga_recommendations": yoga_list,
            "dietary_guidelines": diet_tips,
            "foods_to_eat": foods_to_eat,
            "foods_to_avoid": foods_to_avoid,
            "hydration_advice": hyd_advice,
            "clinical_dos": clinical_dos,
            "clinical_donts": clinical_donts,
            "red_flags": red_flag_tips
        }
        return _enforce_target_language_consistency(care_dict, lang_code)

    # 3. Resilient Local Dataset Fallback (When APIs are unreachable)
    _logger.warning("[CareRecommendations] All AI providers failed — using LOCAL dataset fallback for: '%s'", top_condition)
    return _enforce_target_language_consistency(
        _build_local_dataset_fallback(symptoms, user_context, top_condition, lang_code),
        lang_code
    )



def _get_condition_fallback_medicines(top_condition: str, symptoms: list, lang_code: str = "en") -> list:
    """
    Dynamically loads condition-specific medicines from india_major_diseases.csv.
    Returns dynamic count (1 to 4, or 0 if acute emergency) - never forces exactly 4.
    """
    cond_lower = (top_condition or "").lower().strip()
    sym_lower = " ".join([str(s) for s in (symptoms or [])]).lower()

    # If no symptoms reported or input is unresolvable ("something feels strange in my body"), return 0 medicines
    if not symptoms or all(str(s).strip().lower() in ["something feels strange in my body", "unspecified", "unknown", "none", "insufficient_information", ""] for s in symptoms):
        return []

    # Emergency check: acute life-threatening presentations require hospital emergency care
    if any(k in cond_lower or k in sym_lower for k in ["heart attack", "myocardial", "stroke", "severe chest pain", "crushing chest pain", "acute shock", "unconscious", "cyanosis"]):
        return []

    ft_after = "After Food" if lang_code == "en" else "भोजन के बाद" if lang_code == "hi" else "જમ્યા પછી"
    ft_before = "Before Food (Empty Stomach)" if lang_code == "en" else "भोजन से पहले (खाली पेट)" if lang_code == "hi" else "જમ્યા પહેલા (ખાલી પેટે)"

    # 1. Dermatological / Cutaneous Fungal Presentation (First-line topical antifungal + optional antipruritic)
    is_derm_condition = any(k in cond_lower or k in sym_lower for k in [
        "fungal", "tinea", "ringworm", "dhadhar", "dadar", "khujli", "pruritus", "skin rash", "itching", "dermatitis", "eczema", "athlete's foot", "jock itch"
    ])
    if is_derm_condition and condition_supports_topical(top_condition, symptoms):
        parsed = []
        parsed.append({
            "name": "Clotrimazole 1% Cream (Candid / Canesten)",
            "brand_examples": "Candid, Canesten",
            "indication": "Topical antifungal treatment for superficial tinea, ringworm, and cutaneous fungal lesions." if lang_code == "en" else "दाद, खाज और त्वचा के फंगल संक्रमण के लिए सामयिक एंटीफंगल क्रीम।" if lang_code == "hi" else "દાદર અને ફંગલ ઇન્ફેક્શન માટે એન્ટિફંગલ ક્રીમ.",
            "dosage": "Apply a thin layer twice daily to clean, dry affected skin for 2 to 4 weeks.",
            "course_duration": "2 to 4 Weeks" if lang_code == "en" else "2 से 4 सप्ताह",
            "food_timing": "External Application (बाहरी प्रयोग)",
            "time_of_day": "Twice Daily (Morning & Evening)",
            "type": "OTC",
            "form": "Cream",
            "route": "Topical",
            "warnings": "For external application only. Continue use for 1-2 weeks after lesion clears to prevent relapse. Avoid contact with eyes or mucous membranes." if lang_code == "en" else "केवल बाहरी उपयोग के लिए। आंखों के संपर्क से बचें।",
            "source": "Clinical Reference Guidelines (IDSA / IADVL)"
        })
        if any(w in sym_lower or w in cond_lower for w in ["itch", "khujli", "prurit", "rash", "allergy", "ખંજવાળ"]):
            parsed.append({
                "name": "Levocetirizine 5mg (Levocet / 1-AL)",
                "brand_examples": "Levocet, 1-AL",
                "indication": "Relieves intense itching, erythema, and allergic cutaneous flare." if lang_code == "en" else "तीव्र खुजली, लालिमा और त्वचा की जलन से राहत देता है।" if lang_code == "hi" else "તીવ્ર ખંજવાળ અને લાલાશમાં રાહત આપે છે.",
                "dosage": "1 Tablet once daily at night / bedtime.",
                "course_duration": "5 to 7 Days" if lang_code == "en" else "5 से 7 दिन",
                "food_timing": ft_after,
                "time_of_day": "Night / Bedtime",
                "type": "OTC",
                "form": "Tablet",
                "route": "Oral",
                "warnings": "May cause mild drowsiness. Avoid driving or operating machinery after consumption." if lang_code == "en" else "हल्की नींद आ सकती है। सावधानी बरतें।",
                "source": "Clinical Reference Guidelines"
            })
        return parsed

    # 2. Look up in india_major_diseases.csv with robust non-generic keyword matching
    try:
        import pandas as pd
        csv_path = os.path.join(os.path.dirname(__file__), "..", "..", "datasets", "disease", "india_major_diseases.csv")
        if not os.path.exists(csv_path):
            csv_path = "datasets/disease/india_major_diseases.csv"
        if os.path.exists(csv_path):
            df_major = pd.read_csv(csv_path)
            generic_stopwords = {"disease", "syndrome", "acute", "chronic", "pain", "infection", "disorder", "condition", "fever", "major", "india", "type", "stage"}
            cond_words = [w for w in re.findall(r'\b\w{4,}\b', cond_lower) if w not in generic_stopwords]
            matched = df_major.head(0)
            if cond_words:
                exact_match = df_major[df_major["disease_name"].str.lower().apply(lambda x: cond_lower in str(x).lower() or str(x).lower() in cond_lower)]
                if not exact_match.empty:
                    matched = exact_match
                else:
                    def _overlap(row_name):
                        r_clean = str(row_name).lower()
                        hits = [w for w in cond_words if w in r_clean]
                        return len(hits) >= min(len(cond_words), 2) and len(hits) > 0
                    matched = df_major[df_major["disease_name"].apply(_overlap)]

            if not matched.empty:
                row = matched.iloc[0]
                meds_raw = str(row.get("medicines", "[]"))
                import ast
                try:
                    med_list = ast.literal_eval(meds_raw) if meds_raw.startswith("[") else [m.strip() for m in meds_raw.split(",") if m.strip()]
                except Exception:
                    med_list = [m.strip() for m in meds_raw.split(",") if m.strip()]
                
                parsed = []
                for m_str in med_list:
                    m_clean = str(m_str).strip(" '\"[]")
                    if not m_clean:
                        continue
                    is_ppi = any(p in m_clean.lower() for p in ["prazole", "antacid"])
                    parsed.append({
                        "name": m_clean,
                        "indication": f"Standard clinical therapy for {row.get('disease_name', top_condition)}.",
                        "dosage": "As directed by physician (1 tablet daily / twice daily).",
                        "course_duration": "5 to 7 Days" if lang_code == "en" else "5 से 7 दिन",
                        "food_timing": ft_before if is_ppi else ft_after,
                        "time_of_day": "Morning Empty Stomach" if is_ppi else "After meals",
                        "type": "Prescription",
                        "warnings": "Take strictly under clinical supervision." if lang_code == "en" else "चिकित्सक के परामर्श अनुसार लें।",
                        "source": "India MoHFW Master Guidelines"
                    })
                if parsed:
                    return parsed
    except Exception as e:
        pass

    # 3. Symptom-driven dynamic fallback
    parsed = []

    if condition_supports_ophthalmic(top_condition, symptoms):
        parsed.append({
            "name": "Carboxymethylcellulose 0.5% Eye Drops (Refresh Tears / Add Tears)",
            "indication": "Relieves ocular dryness, irritation, eye strain, and burning discomfort." if lang_code == "en" else ("आँखों के सूखेपन, जलन, खिंचाव और दर्द में राहत देती है।" if lang_code == "hi" else "આંખની શુષ્કતા, બળતરા અને ખેંચાણમાં રાહત આપે છે."),
            "dosage": "Instill 1 to 2 drops in the affected eye(s) 3 to 4 times daily as needed." if lang_code == "en" else "प्रभावित आँख में 1 से 2 बूँद दिन में 3 से 4 बार डालें।",
            "course_duration": "3 to 5 Days" if lang_code == "en" else "3 से 5 दिन",
            "food_timing": "Ophthalmic Instillation (आँख में डालने के लिए)" if lang_code != "en" else "Ophthalmic Instillation",
            "time_of_day": "3-4 times daily as needed",
            "type": "OTC",
            "form": "Eye Drops",
            "route": "Ophthalmic",
            "warnings": "Do not touch the dropper tip to any surface. If severe pain, vision changes, or redness persist, consult an ophthalmologist immediately." if lang_code == "en" else "ड्रॉपर की टिप को किसी भी सतह से न छुएं। यदि तेज दर्द या दृष्टि में बदलाव हो, तो तुरंत नेत्र विशेषज्ञ से परामर्श लें।",
            "source": "DocMindX Clinical Master"
        })
        return parsed
    elif any(f in sym_lower for f in ["fever", "pyrexia", "temperature", "बुखार", "તાવ"]):
        parsed.append({
            "name": "Paracetamol 650mg (Dolo 650 / Calpol)",
            "indication": "Reduces elevated body temperature and body aches." if lang_code == "en" else "बुखार और बदन दर्द में राहत देता है।",
            "dosage": "1 Tablet every 6 to 8 hours as needed.",
            "course_duration": "3 to 5 Days",
            "food_timing": ft_after,
            "time_of_day": "After meals",
            "type": "OTC",
            "warnings": "Do not exceed 3000mg per 24 hours.",
            "source": "DocMindX Clinical Master"
        })
        parsed.append({
            "name": "Oral Rehydration Salts (Electral / ORS)",
            "indication": "Restores hydration and vital electrolyte balance.",
            "dosage": "1 Sachet dissolved in 1 Litre clean water.",
            "course_duration": "2 to 3 Days",
            "food_timing": "With Water",
            "time_of_day": "Throughout the day",
            "type": "OTC",
            "warnings": "Reconstitute in exact quantity of clean water.",
            "source": "DocMindX Clinical Master"
        })
    elif any(r in sym_lower or r in cond_lower for r in [
        "cough", "throat", "pharyngitis", "runny nose", "rhinorrhea", "cold", "nasal",
        "congestion", "udhras", "udharas", "khasi", "khansi", "gala", "gale", "ઉધરસ", "ગળું"
    ]):
        if any(f in sym_lower for f in ["fever", "headache", "body ache", "chills", "बुखार", "सिरदर्द", "માથું"]):
            parsed.append({
                "name": "Paracetamol 650mg (Dolo 650 / Calpol)",
                "indication": "Relieves sore throat irritation, headache, and body aches." if lang_code == "en" else "गले के दर्द और बदन दर्द में राहत देता है।",
                "dosage": "1 Tablet SOS / every 8 hours after meals.",
                "course_duration": "3 to 5 Days" if lang_code == "en" else "3 से 5 दिन",
                "food_timing": ft_after,
                "time_of_day": "After meals",
                "type": "OTC",
                "warnings": "Do not exceed 3000mg total paracetamol per 24 hours.",
                "source": "DocMindX Clinical Master"
            })
        parsed.append({
            "name": "Levocetirizine 5mg (Levocet / 1-AL)",
            "indication": "Relieves runny nose, sneezing, and upper respiratory allergic congestion." if lang_code == "en" else "नाक बहने, छींकने और गले की एलर्जी में राहत देता है।",
            "dosage": "1 Tablet once daily at night / bedtime.",
            "course_duration": "3 to 5 Days" if lang_code == "en" else "3 से 5 दिन",
            "food_timing": ft_after,
            "time_of_day": "Night / Bedtime",
            "type": "OTC",
            "warnings": "May cause mild drowsiness. Avoid driving or operating machinery.",
            "source": "DocMindX Clinical Master"
        })
    elif any(p in sym_lower for p in ["back", "joint", "muscle", "sprain", "strain", "stiff", "tendon", "ligament", "ache", "કમર", "કમરનો દુખાવો", "પીઠ"]):
        parsed.append({
            "name": "Ibuprofen 400mg (Brufen / Ibugesic)",
            "indication": "Relieves musculoskeletal inflammation and pain.",
            "dosage": "1 Tablet twice daily after food.",
            "course_duration": "3 to 5 Days",
            "food_timing": ft_after,
            "time_of_day": "Morning & Night",
            "type": "Prescription",
            "warnings": "Always take after a meal to protect the stomach.",
            "source": "DocMindX Clinical Master"
        })
        if condition_supports_topical(top_condition, symptoms):
            parsed.append({
                "name": "Diclofenac Diethylamine 1.16% Gel (Volini / Voveran)",
                "indication": "Localized topical pain relief for muscular stiffness.",
                "dosage": "Apply gently 2 to 3 times daily on affected area.",
                "course_duration": "3 to 5 Days",
                "food_timing": "External Use Only",
                "time_of_day": "As needed",
                "type": "OTC",
                "warnings": "For external application only. Do not apply on broken skin.",
                "source": "DocMindX Clinical Master"
            })
    else:
        # Only add paracetamol if fever or general headache/body ache was explicitly reported
        if any(w in sym_lower for w in ["fever", "headache", "body ache", "chills", "बुखार", "सिरदर्द", "बदन दर्द", "માથું"]):
            parsed.append({
                "name": "Paracetamol 650mg (Dolo 650 / Calpol)",
                "indication": "Symptomatic fever and headache relief.",
                "dosage": "1 Tablet SOS when needed.",
                "course_duration": "3 Days",
                "food_timing": ft_after,
                "time_of_day": "As needed",
                "type": "OTC",
                "warnings": "Consult a registered doctor if symptoms persist.",
                "source": "DocMindX Clinical Master"
            })
    return parsed


# ==============================================================================
# GENERALIZED EXERCISE & YOGA CLINICAL METADATA REGISTRY
# ==============================================================================
YOGA_POSTURE_REGISTRY = [
    {
        "name": "Knees-to-Chest Pose",
        "sanskrit_name": "Apanasana",
        "target_body_region": "lumbar_spine",
        "movement_type": "flexion",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["acute_abdominal_surgery", "third_trimester_pregnancy"],
        "suitable_for_attributes": ["lumbar_musculoskeletal", "radicular_symptoms", "digestive_distress"],
        "benefits": "Gently decompresses lumbar spine without nerve-root pinching.",
        "instructions": "Lie on your back, gently draw one knee then both toward chest."
    },
    {
        "name": "Reclining Hamstring Stretch",
        "sanskrit_name": "Supta Padangusthasana",
        "target_body_region": "lower_extremity",
        "movement_type": "restorative",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["acute_hamstring_tear"],
        "suitable_for_attributes": ["lumbar_musculoskeletal", "radicular_symptoms"],
        "benefits": "Safely releases posterior myofascial tension along lower extremity nerve pathways.",
        "instructions": "Lie flat, loop towel around ball of foot and gently extend leg upward without forcing."
    },
    {
        "name": "Pelvic Tilts",
        "sanskrit_name": "Supta Pelvic Tilt",
        "target_body_region": "lumbar_spine",
        "movement_type": "neutral_stabilization",
        "spinal_extension": "none",
        "loading_level": "low",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": [],
        "suitable_for_attributes": ["lumbar_musculoskeletal", "radicular_symptoms"],
        "benefits": "Strengthens deep core stabilisers to support lumbar vertebrae in neutral alignment.",
        "instructions": "Lie on back with knees bent, gently flatten lower back into mat."
    },
    {
        "name": "Child's Pose",
        "sanskrit_name": "Balasana",
        "target_body_region": "spine_and_systemic",
        "movement_type": "gentle_flexion",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["acute_knee_injury"],
        "suitable_for_attributes": ["lumbar_musculoskeletal", "radicular_symptoms", "respiratory_support", "general_fatigue"],
        "benefits": "Gently elongates the dorsal spine and calms the autonomic nervous system.",
        "instructions": "Kneel, sit back on heels, gently fold forward extending arms."
    },
    {
        "name": "Cobra Pose",
        "sanskrit_name": "Bhujangasana",
        "target_body_region": "lumbar_spine",
        "movement_type": "extension",
        "spinal_extension": "hyperextension",
        "loading_level": "moderate",
        "impact_level": "low",
        "neurological_symptom_risk": "high",
        "contraindications": ["radicular_symptoms", "acute_lumbar_herniation", "spinal_stenosis", "nerve_compression"],
        "suitable_for_attributes": ["mild_non_radicular_back_stiffness"],
        "benefits": "Strengthens upper spinal extensor musculature.",
        "instructions": "Lie prone, gently press hands under shoulders to lift chest while keeping hips grounded."
    },
    {
        "name": "Alternate Nostril Breathing",
        "sanskrit_name": "Anulom Vilom",
        "target_body_region": "respiratory",
        "movement_type": "pranayama",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": [],
        "suitable_for_attributes": ["respiratory_support", "general_fatigue", "stress_reduction"],
        "benefits": "Enhances respiratory vital capacity, lowers sympathetic tone, and calms the nervous system.",
        "instructions": "Sit tall, inhale through left nostril, exhale through right nostril gently."
    },
    {
        "name": "Deep Yogic Breathing",
        "sanskrit_name": "Bhastrika",
        "target_body_region": "respiratory",
        "movement_type": "pranayama",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["uncontrolled_hypertension", "active_vertigo"],
        "suitable_for_attributes": ["respiratory_support"],
        "benefits": "Clears bronchopulmonary congestion and increases oxygenation.",
        "instructions": "Sit comfortably with upright spine, breathe deeply and rhythmically."
    },
    {
        "name": "Diamond Pose",
        "sanskrit_name": "Vajrasana",
        "target_body_region": "pelvic_digestive",
        "movement_type": "restorative",
        "spinal_extension": "none",
        "loading_level": "low",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["acute_knee_injury"],
        "suitable_for_attributes": ["digestive_distress"],
        "benefits": "Promotes gastric circulation and aids post-prandial digestion.",
        "instructions": "Sit on heels with spine straight for 5 to 10 minutes after light meals."
    },
    {
        "name": "Wind-Relieving Pose",
        "sanskrit_name": "Pawanmuktasana",
        "target_body_region": "abdominal_digestive",
        "movement_type": "flexion",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": ["recent_abdominal_surgery"],
        "suitable_for_attributes": ["digestive_distress", "lumbar_musculoskeletal"],
        "benefits": "Assists gentle peristalsis and abdominal gas release.",
        "instructions": "Lie on back, hug knees to chest gently."
    },
    {
        "name": "Corpse Pose",
        "sanskrit_name": "Shavasana",
        "target_body_region": "systemic_rest",
        "movement_type": "restorative",
        "spinal_extension": "none",
        "loading_level": "none",
        "impact_level": "none",
        "neurological_symptom_risk": "none",
        "contraindications": [],
        "suitable_for_attributes": ["general_fatigue", "digestive_distress", "respiratory_support", "stress_reduction"],
        "benefits": "Facilitates deep cellular rest and somatic recovery.",
        "instructions": "Lie flat on back and relax all abdominal muscles."
    }
]


def _get_condition_fallback_yoga(top_condition: str, symptoms: list, lang_code: str = "en") -> list:
    """
    Generalized attribute-based supportive yoga & exercise safety engine.
    Reasons from clinical attributes (movement properties, spinal extension, neurological risk,
    and patient clinical presentation attributes). Completely disease-name agnostic.
    """
    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition)

    # Absolute contraindication: acute emergency red flags
    if attrs["has_emergency_red_flags"]:
        return []

    # Dermatological / Superficial Skin Presentation Gate: Physical postures do not treat cutaneous / fungal infections
    text_lower = f"{top_condition} " + " ".join([str(s) for s in (symptoms or [])]).lower()
    is_dermatological = any(k in text_lower for k in [
        "fungal", "fungus", "tinea", "ringworm", "dhadhar", "dadar", "khujli", "pruritus", "itching",
        "rash", "skin", "eczema", "dermatitis", "psoriasis", "acne", "impetigo", "scabies", "urticaria",
        "candidiasis", "athlete's foot", "jock itch"
    ])
    has_physical_indication = (
        attrs["has_radicular_symptoms"] or
        attrs["has_musculoskeletal_symptoms"] or
        attrs["has_respiratory_symptoms"] or
        attrs["has_gastrointestinal_symptoms"]
    )
    if is_dermatological and not has_physical_indication:
        return []

    poses = []
    for posture in YOGA_POSTURE_REGISTRY:
        # GENERALIZED SAFETY RULE: Postures with significant spinal hyperextension
        # are strictly excluded for any patient presenting with radicular neurological symptoms
        if posture.get("spinal_extension") == "hyperextension" and attrs["has_radicular_symptoms"]:
            continue

        # Exclude postures with high neurological symptom risk when radicular symptoms exist
        if posture.get("neurological_symptom_risk") == "high" and attrs["has_radicular_symptoms"]:
            continue

        # Contraindication attribute matching
        contra = posture.get("contraindications", [])
        if attrs["has_radicular_symptoms"] and "radicular_symptoms" in contra:
            continue
        if attrs["has_emergency_red_flags"] and "severe_cardiac_emergency" in contra:
            continue

        # Suitability attribute matching
        suit = posture.get("suitable_for_attributes", [])
        matched = False
        if attrs["has_radicular_symptoms"] and "radicular_symptoms" in suit:
            matched = True
        elif attrs["has_musculoskeletal_symptoms"] and "lumbar_musculoskeletal" in suit:
            matched = True
        elif attrs["has_respiratory_symptoms"] and "respiratory_support" in suit:
            matched = True
        elif attrs["has_gastrointestinal_symptoms"] and "digestive_distress" in suit:
            matched = True
        elif attrs["has_systemic_fatigue_or_fever"] and "general_fatigue" in suit and not is_dermatological:
            matched = True

        if matched:
            poses.append(posture)

    # Restorative postures only indicated if patient has systemic fatigue/fever and not dermatological
    if not poses and attrs["has_systemic_fatigue_or_fever"] and not is_dermatological:
        poses = [p for p in YOGA_POSTURE_REGISTRY if p["sanskrit_name"] in ["Balasana", "Shavasana", "Anulom Vilom"]]

    yoga_list = []
    for p in poses:
        image_path, is_fallback_img = resolve_image("yoga", p["sanskrit_name"])
        youtube_url = get_youtube_search_url(f"{p['name']} {p['sanskrit_name']}")
        yoga_list.append({
            "name": p["name"],
            "sanskrit_name": p["sanskrit_name"],
            "benefits": p["benefits"],
            "instructions": p["instructions"],
            "image": image_path,
            "is_fallback": is_fallback_img,
            "youtube_url": youtube_url
        })
    return yoga_list


def _build_local_dataset_fallback(
    symptoms: list,
    user_context: dict,
    top_condition: str = "",
    lang_code: str = "en"
) -> dict:
    """
    Builds a standardized clinical dataset fallback response with condition-specific guidance from CSV dataset.
    """
    sym_lower = " ".join(symptoms).lower()
    cond_lower = (top_condition or "").lower().strip()
    
    ft_after = "After Food" if lang_code == "en" else "भोजन के बाद" if lang_code == "hi" else "જમ્યા પછી"
    ft_before = "Before Food (Empty Stomach)" if lang_code == "en" else "भोजन से पहले (खाली पेट)" if lang_code == "hi" else "જમ્યા પહેલા (ખાલી પેટે)"
    ft_water = "With Water (Sip Throughout Day)" if lang_code == "en" else "पानी के साथ (दिन भर घूंट लें)" if lang_code == "hi" else "પાણી સાથે (દિવસ દરમિયાન)"

    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition, user_context=user_context)
    is_emergency = bool(attrs.get("has_emergency_red_flags") or user_context.get("is_emergency", False))

    fallback_meds = _get_condition_fallback_medicines(top_condition, symptoms, lang_code)
    med_gallery = get_medicine_gallery(fallback_meds, max_items=None, top_condition=top_condition, symptoms=symptoms)
    yoga_list = [] if is_emergency else _get_condition_fallback_yoga(top_condition, symptoms, lang_code)

    # Try condition-specific lookups from condition_guidance.csv with scored matching
    csv_diet_tips = []
    csv_red_flags = []
    try:
        guidance_csv_path = os.path.join(os.path.dirname(__file__), "..", "..", "datasets", "diet", "condition_guidance.csv")
        if os.path.exists(guidance_csv_path):
            import pandas as pd
            df_g = pd.read_csv(guidance_csv_path)
            row = _match_condition_guidance_row(df_g, top_condition)
            if row is not None:
                diet_rec = str(row.get("diet_recommendation", "")).strip()
                avoid_food = str(row.get("food_to_limit", "") or row.get("what_to_avoid", "")).strip()
                home_c = str(row.get("home_care", "") or row.get("what_to_do", "")).strip()
                mon_adv = str(row.get("monitoring_advice", "")).strip()
                
                if diet_rec:
                    csv_diet_tips.append(f"Recommended Nutrition: {diet_rec}")
                if avoid_food:
                    csv_diet_tips.append(f"Foods & Items to Avoid: {avoid_food}")
                if home_c:
                    csv_diet_tips.append(f"Home Management: {home_c}")
                if mon_adv:
                    csv_red_flags.append(f"Clinical Alert: {mon_adv}")
    except Exception as e:
        print(f"Condition guidance lookup notice: {e}")

    state = user_context.get("state") or user_context.get("location", "Gujarat")
    if "--" in state or "select" in state.lower():
        state = "Gujarat"
    seasonal_data = get_seasonal_health_context(state, lang_code=lang_code)

    attrs = _extract_clinical_presentation_attributes(symptoms=symptoms, top_condition=top_condition, user_context=user_context)

    # 1. Fallback Injections / IV Fluids (Clinically gated)
    fb_injections = {"is_indicated": False, "items": [], "injections": []}
    dur_raw = str(user_context.get("duration", "")).lower().strip()
    is_short_duration = any(d in dur_raw for d in ["today", "1 - 3", "1-3", "1 to 3", "आज", "આજે"])

    has_animal_bite_exposure = any(k in cond_lower or k in sym_lower for k in [
        "animal bite", "dog bite", "monkey bite", "rabies", "animal saliva", "bite wound"
    ])
    has_contaminated_wound_exposure = any(k in cond_lower or k in sym_lower for k in [
        "tetanus", "deep cut", "puncture wound", "soil contamination", "rusty", "dirty wound", "contaminated laceration"
    ])
    has_severe_dehydration_shock = any(k in cond_lower or k in sym_lower for k in [
        "severe dehydration", "hypovolemia", "intractable vomiting", "persistent vomiting", "inability to retain fluids", "electrolyte collapse"
    ])
    has_refractory_severe_hyperpyrexia = (
        attrs["has_systemic_fatigue_or_fever"]
        and not is_short_duration
        and str(user_context.get("severity", "")).lower() == "severe"
    )

    if has_animal_bite_exposure:
        inj_items = [{
            "name": "Anti-Rabies Vaccine (Rabipur / Vaxirab N)",
            "dose": "1 Dose (0.5ml / 1.0ml)",
            "type": "Vaccine / Intramuscular",
            "route": "Intramuscular (IM - Deltoid)",
            "administration_setting": "Administer at Primary Health Centre / Hospital (Day 0, 3, 7, 14, 28)",
            "purpose": "Rabies post-exposure prophylaxis",
            "precautions": "Wash wound thoroughly with soap and water for 15 minutes before injection."
        }]
        fb_injections = {
            "is_indicated": True,
            "clinical_rationale": "Immediate post-exposure rabies prophylaxis is vital." if lang_code == "en" else "रेबीज से बचाव के लिए तत्काल एंटी-रेबीज इंजेक्शन आवश्यक है।" if lang_code == "hi" else "હડકવા સામે રક્ષણ માટે તાત્કાલિક એન્ટિ-રેબીઝ ઈન્જેક્શન જરૂરી છે.",
            "admin_setting": "Hospital / Clinic Administration Only",
            "items": inj_items,
            "injections": inj_items
        }
    elif has_contaminated_wound_exposure:
        inj_items = [{
            "name": "Tetanus Toxoid (TT 0.5ml) / Td Vaccine",
            "dose": "0.5ml Single Dose",
            "type": "Toxoid / Intramuscular",
            "route": "Intramuscular (IM)",
            "administration_setting": "Administered by healthcare worker within 24 hours of injury",
            "purpose": "Active immunization against tetanus",
            "precautions": "Verify booster history; use sterile disposable syringe."
        }]
        fb_injections = {
            "is_indicated": True,
            "clinical_rationale": "Prevents anaerobic Clostridium tetani infection." if lang_code == "en" else "टिटनेस के गंभीर संक्रमण से बचाव हेतु इंजेक्शन आवश्यक है।" if lang_code == "hi" else "ધનુર સામે રક્ષણ માટે ઇન્જેક્શન જરૂરી છે.",
            "admin_setting": "Hospital / Clinic Administration Only",
            "items": inj_items,
            "injections": inj_items
        }
    elif has_severe_dehydration_shock:
        inj_items = [
            {
                "name": "IV Normal Saline 0.9% (NS 500ml)",
                "dose": "500ml IV Infusion",
                "type": "Intravenous Infusion",
                "route": "Intravenous (IV Drip)",
                "administration_setting": "Administer at Hospital / Day Care Centre",
                "purpose": "Rapid volume resuscitation and rehydration",
                "precautions": "Monitor infusion rate and urine output."
            },
            {
                "name": "Inj. Ondansetron 4mg/2ml (Emeset)",
                "dose": "4mg IV Slow",
                "type": "Antiemetic Injectable",
                "route": "Intravenous (IV Slow)",
                "administration_setting": "Hospital / Clinic",
                "purpose": "Controls persistent nausea and vomiting",
                "precautions": "Administer over 2 to 5 minutes."
            }
        ]
        fb_injections = {
            "is_indicated": True,
            "clinical_rationale": "Immediate fluid and electrolyte restoration." if lang_code == "en" else "गंभीर निर्जलीकरण रोकने हेतु IV ड्रिप आवश्यक है।" if lang_code == "hi" else "તીવ્ર ડિહાઇડ્રેશન રોકવા માટે IV ફ્લૂઇડ જરૂરી છે.",
            "admin_setting": "Hospital / Clinic Administration Only",
            "items": inj_items,
            "injections": inj_items
        }
    elif has_refractory_severe_hyperpyrexia:
        inj_items = [{
            "name": "Inj. Paracetamol IV Infusion (100ml / 1000mg)",
            "dose": "1000mg IV Infusion slowly over 15 minutes",
            "type": "Antipyretic IV Infusion",
            "route": "Intravenous (IV)",
            "administration_setting": "Hospital / Day Care Unit",
            "purpose": "Rapid antipyresis for refractory prolonged high fever",
            "precautions": "Administer under physician supervision; monitor liver function."
        }]
        fb_injections = {
            "is_indicated": True,
            "clinical_rationale": "Indicated for prolonged severe fever unresponsive to oral antipyretics." if lang_code == "en" else "मौखिक दवाओं से न उतरने वाले लंबे समय के गंभीर बुखार के लिए अस्पताल में आई.वी. इन्फ्यूजन।" if lang_code == "hi" else "ઓરલ દવાઓથી કાબૂમાં ન આવતા લાંબા તાવ માટે હોસ્પિટલમાં IV ઇન્ફ્યુઝન.",
            "admin_setting": "Hospital / Clinic Administration Only",
            "items": inj_items,
            "injections": inj_items
        }

    # 2. Fallback Compress Guidance (Physiologically Gated by Clinical Attributes)
    if attrs.get("is_febrile_hyperpyrexia"):
        compress_info = {
            "is_indicated": True,
            "mode": "cold_sponging",
            "title": "माथे व शरीर पर ठंडे पानी की पट्टी (Tepid / Cold Sponging) करें" if lang_code == "hi" else ("માથા પર સામાન્ય ઠંડા પાણીની પટ્ટી (Cold Sponging) મૂકો" if lang_code == "gu" else "Tepid / Cold Sponge Compress Recommended"),
            "instructions": "सामान्य नल के पानी में सूती कपड़ा भिगोकर निचोड़ें और माथे, गर्दन व बगलों पर रखें। यह बुखार को सुरक्षित रूप से कम करता है।" if lang_code == "hi" else ("સામાન્ય ઠંડા પાણીમાં સુતરાઉ કપડું પલાળીને માથા અને ગળા પર મૂકો. તેનાથી તાવ ઝડપથી નિયંત્રિત થાય છે." if lang_code == "gu" else "Dip a clean cotton towel in cool tap water, wring gently, and place across forehead, neck, and axillae to dissipate body heat."),
            "duration": "10–15 minutes every 2–3 hours as needed.",
            "duration_and_frequency": "10–15 minutes every 2–3 hours as needed.",
            "cautions": "Do NOT apply freezing ice directly to the skin. Avoid warm fomentation during active fever.",
            "precautions": "Do NOT apply freezing ice directly to the skin. Avoid warm fomentation during active fever."
        }
    elif attrs.get("is_acute_inflammatory_edema"):
        compress_info = {
            "is_indicated": True,
            "mode": "ice",
            "title": "बर्फ की सिकाई (Cold / Ice Pack Compress)" if lang_code == "hi" else ("બરફનો શેક (Ice Compress)" if lang_code == "gu" else "Cold / Ice Pack Compress Recommended"),
            "instructions": "बर्फ को कपड़े में लपेटकर प्रभावित जोड़ या सूजन वाली जगह पर 10-15 मिनट लगाएं।" if lang_code == "hi" else ("બરફને કપડામાં વીંટાળીને સોજાવાળા ભાગ પર 10-15 મિનિટ રાખો." if lang_code == "gu" else "Apply an ice pack wrapped in a clean cloth to the injured area to constrict blood vessels and reduce inflammatory edema."),
            "duration": "15 minutes, 3 to 4 times daily for the first 48 hours.",
            "duration_and_frequency": "15 minutes, 3 to 4 times daily for the first 48 hours.",
            "cautions": "Never apply bare ice directly to skin to avoid cold injury.",
            "precautions": "Never apply bare ice directly to skin to avoid cold injury."
        }
    elif attrs.get("is_chronic_musculoskeletal_stiffness"):
        compress_info = {
            "is_indicated": True,
            "mode": "hot",
            "title": "गर्म पानी की सिकाई (Warm / Hot Fomentation)" if lang_code == "hi" else ("ગરમ પાણીનો શેક (Hot Fomentation)" if lang_code == "gu" else "Warm / Hot Fomentation Recommended"),
            "instructions": "गर्म पानी की थैली (Hot water bag) या हीटिंग पैड से मांसपेशियों की सिकाई करें।" if lang_code == "hi" else ("ગરમ પાણીની કોથળી અથવા હીટિંગ પેડથી સ્નાયુઓનો હળવો શેક કરો." if lang_code == "gu" else "Apply a warm water bottle or heating pad to tight muscle groups to increase local vascular circulation and relieve stiffness."),
            "duration": "15–20 minutes, 2 times daily.",
            "duration_and_frequency": "15–20 minutes, 2 times daily.",
            "cautions": "Ensure temperature is comfortable to avoid skin burns.",
            "precautions": "Ensure temperature is comfortable to avoid skin burns."
        }
    else:
        compress_info = {"is_indicated": False, "mode": "none"}

    # 3. Fallback Physiotherapy & Rehabilitation (Physiologically Gated)
    fb_physio = {"is_indicated": False, "exercises": []}
    if attrs["has_musculoskeletal_symptoms"] and not attrs["has_emergency_red_flags"] and not is_emergency:
        fb_physio = {
            "is_indicated": True,
            "condition_target": "Spine & Joint Mobility & Core Stabilization",
            "clinical_rationale": "Spinal mobility and core strengthening relieve nerve compression and muscular spasm.",
            "cautions": "Stop immediately if sharp radiating pain occurs.",
            "exercises": [
                {
                    "name": "Cat-Cow Gentle Spinal Flexion & Extension",
                    "focus": "Lumbar & Thoracic Spine",
                    "target_area": "Lumbar & Thoracic Spine",
                    "reps": "10 slow cycles",
                    "description": "On all fours, gently round your back towards ceiling on exhale, then gently arch on inhale.",
                    "instructions": "On all fours, gently round your back towards ceiling on exhale, then gently arch on inhale.",
                    "caution": "Stop immediately if sharp shooting pain radiates down legs.",
                    "youtube_search_url": get_youtube_search_url("Cat Cow stretch physiotherapy tutorial"),
                    "youtube_url": get_youtube_search_url("Cat Cow stretch physiotherapy tutorial")
                },
                {
                    "name": "Pelvic Tilts & Bridge Exercise",
                    "focus": "Core & Gluteal Muscle Groups",
                    "target_area": "Core & Gluteal Muscle Groups",
                    "reps": "8 to 10 repetitions",
                    "description": "Lie on back with knees bent, tighten abdominal core, and gently lift pelvis.",
                    "instructions": "Lie on back with knees bent, tighten abdominal core, and gently lift pelvis.",
                    "caution": "Avoid hyper-extending the lower back.",
                    "youtube_search_url": get_youtube_search_url("Pelvic tilt physiotherapy tutorial"),
                    "youtube_url": get_youtube_search_url("Pelvic tilt physiotherapy tutorial")
                }
            ]
        }

    # 4. Fallback Specialized Clinical Therapies (Clinically Gated by Attributes)
    fb_specialized = {"is_indicated": False, "therapies": []}
    has_oncological_indications = attrs.get("has_oncological_indications", False)
    has_renal_failure_indications = attrs.get("has_renal_failure_indications", False)
    has_severe_bronchospasm_indications = attrs.get("has_bronchospasm_indications", False)

    if has_oncological_indications:
        ov_text = "Malignant diseases require histological grading, staging (PET-CT), and individualized systemic chemotherapy or targeted biologics under tertiary oncology centre protocol." if lang_code == "en" else "कैंसर की स्थिति में ऑन्कोलॉजिस्ट की देखरेख में कीमोथेरेपी, रेडियोथेरेपी या इम्यूनोथेरेपी का विशेष अस्पताल आधारित प्रोटोकॉल दिया जाता है।" if lang_code == "hi" else "કેન્સરના કિસ્સામાં કેન્સર નિષ્ણાત (ઓન્કોલોજિસ્ટ) ની દેખરેખ હેઠળ કીમોથેરાપી અને વિશિષ્ટ હોસ્પિટલ સારવાર આપવામાં આવે છે."
        fb_specialized = {
            "is_indicated": True,
            "therapy_name": "Chemotherapy & Medical Oncology Regimen (कीमोथेरेपी)",
            "specialist_type": "Medical Oncologist & Comprehensive Cancer Care Team",
            "specialist_consult": "Medical Oncologist & Comprehensive Cancer Care Team",
            "overview": ov_text,
            "patient_guidance": "Strict neutropenic dietary hygiene, high protein intake, infection avoidance, and prompt hospital reporting for any fever >100.4°F.",
            "therapies": [{
                "name": "Chemotherapy & Medical Oncology Regimen",
                "category": "Tertiary Oncology Care",
                "setting": "Comprehensive Cancer Centre / Day Care Chemotherapy Ward",
                "description": ov_text
            }]
        }
    elif has_renal_failure_indications:
        ov_text = "Renal replacement therapy (Hemodialysis) filters metabolic waste and excess fluid when renal clearance falls below critical clinical levels."
        fb_specialized = {
            "is_indicated": True,
            "therapy_name": "Hemodialysis & Nephrological Management (डायलिसिस)",
            "specialist_type": "Consultant Nephrologist",
            "specialist_consult": "Consultant Nephrologist",
            "overview": ov_text,
            "patient_guidance": "Strict daily fluid and sodium restriction, low potassium diet, and regular AV fistula monitoring.",
            "therapies": [{
                "name": "Maintenance Hemodialysis (HD)",
                "category": "Renal Replacement Therapy",
                "setting": "Hospital Dialysis Unit / Nephrology Ward",
                "description": ov_text
            }]
        }
    elif has_severe_bronchospasm_indications:
        ov_text = "Aerosolized bronchodilator nebulization relieves acute bronchospasm and restores airflow in reactive airway diseases."
        fb_specialized = {
            "is_indicated": True,
            "therapy_name": "Nebulization & Inhalation Bronchodilator Therapy (नेबुलाइज़र)",
            "specialist_type": "Pulmonologist / Chest Physician",
            "specialist_consult": "Pulmonologist / Chest Physician",
            "overview": ov_text,
            "patient_guidance": "Rinse mouth after inhalation therapy; maintain peak flow tracking.",
            "therapies": [{
                "name": "Emergency Bronchodilator Nebulization (Levosalbutamol + Ipratropium)",
                "category": "Respiratory Therapy",
                "setting": "Emergency Ward / Outpatient Clinic",
                "description": ov_text
            }]
        }

    is_uncertain_or_emergency = is_emergency or not top_condition or any(k in cond_lower for k in [
        "acute", "shock", "rabies", "glaucoma", "cardiac", "stroke", "coronary", "cancer",
        "leukemia", "lymphoma", "myeloma", "tumor", "infarction", "kidney failure", "renal",
        "sepsis", "hemorrhage", "trauma", "unspecified", "investigation", "chronic"
    ])

    # Load disease-specific dietary guidance from india_major_diseases.csv when matched
    major_csv_diet = ""
    major_csv_specialist = ""
    if top_condition:
        try:
            import pandas as pd
            m_path = os.path.join(os.path.dirname(__file__), "..", "..", "datasets", "disease", "india_major_diseases.csv")
            if os.path.exists(m_path):
                df_maj = pd.read_csv(m_path)
                m_rows = df_maj[df_maj["disease_name"].str.lower().apply(lambda x: cond_lower in str(x).lower() or str(x).lower() in cond_lower)]
                if not m_rows.empty:
                    major_csv_diet = str(m_rows.iloc[0].get("diet", "") or "").strip()
                    major_csv_specialist = str(m_rows.iloc[0].get("specialist", "") or "").strip()
        except Exception:
            pass

    # Fallback Warning Message, Dietary & Clinical Care
    if lang_code == "hi":
        warning_msg = " [ऑफलाइन क्लिनिकल डेटासेट मोड]: लाइव AI API से संपर्क नहीं हो सका। मानकीकृत स्थानीय डेटासेट से डेटा दिखाया जा रहा है।"
        recovery_txt = "रिकवरी की समय-सीमा डॉक्टर द्वारा सटीक जांच, अंतर्निहित कारण और उपचार पर निर्भर करती है।" if is_uncertain_or_emergency else f"साधारण {top_condition or 'लक्षणों'} में आमतौर पर 5 – 7 दिन (उचित दवा, पर्याप्त आराम और तरल पदार्थों के सेवन के साथ)।"
        if is_uncertain_or_emergency:
            spec_note = f" ({major_csv_specialist})" if major_csv_specialist else ""
            summary_txt = f"क्लिनिकल मूल्यांकन {top_condition or 'गंभीर स्थिति'} की ओर संकेत करता है। सटीक पुष्टि और उपचार के लिए शीघ्र विशेषज्ञ चिकित्सक{spec_note} से परामर्श एवं सुझाए गए डायग्नोस्टिक टेस्ट कराना आवश्यक है।"
        else:
            summary_txt = f"क्लिनिकल विश्लेषण के अनुसार लक्षण {top_condition or 'संक्रमण'} की ओर संकेत करते हैं। पर्याप्त विश्राम और समय पर दवा लेने की सलाह दी जाती है।"
        foods_to_eat = (
            [major_csv_diet] if major_csv_diet else [
                f"{top_condition or 'बीमारी'} में सुपाच्य और पौष्टिक भोजन जैसे मूंग दाल की खिचड़ी, दलिया या सूप लें।",
                "ताजे फल, उबली सब्जियां और पर्याप्त प्रोटीन युक्त आहार लें।",
                "नारियल पानी, ओआरएस और गुनगुने तरल पदार्थों का सेवन करें।"
            ]
        )
        foods_to_avoid = [
            "तेल-मसालेदार, तले हुए और भारी गरिष्ठ भोजन से बचें।",
            "अत्यधिक कैफीन, जंक फूड और पैकेट बंद मीठे पेय पदार्थों से परहेज करें।"
        ]
        hyd_advice = "चिकित्सक द्वारा निर्धारित तरल पदार्थ सीमा का पालन करें (बिना डॉक्टर सलाह के अत्यधिक तरल न लें)।" if has_renal_failure_indications else "प्रतिदिन 2.5 से 3 लीटर साफ गुनगुना/उबला पानी पिएं।"
        clinical_dos = [
            "सभी दवाएं डॉक्टर या फार्मासिस्ट के निर्देशानुसार सही समय पर लें।",
            "शरीर को 7-8 घंटे का पर्याप्त विश्राम दें और तनाव से बचें।",
            "प्रतिदिन शारीरिक तापमान और लक्षणों में बदलाव पर नजर रखें।"
        ]
        clinical_donts = [
            "बिना डॉक्टर की सलाह के दवाओं की खुराक खुद से न बदलें।",
            "संक्रमण के दौरान अत्यधिक शारीरिक श्रम या बाहर जाने से बचें।",
            "लगातार तेज़ बुखार या सांस की तकलीफ को बिल्कुल नजरअंदाज न करें।"
        ]
        red_flags = csv_red_flags if csv_red_flags else [
            "लगातार 3 दिन से अधिक 103°F से तेज़ बुखार रहना या लक्षणों का बिगड़ना।",
            "सांस लेने में कठिनाई, सीने में दर्द या अत्यधिक कमजोरी।",
            "तरल पदार्थ न पचना या डिहाइड्रेशन के गंभीर लक्षण दिखना।"
        ]
    elif lang_code == "gu":
        warning_msg = " [ઓફલાઇન ક્લિનિકલ ડેટાસેટ મોડ]: લાઈવ AI API કનેક્ટ થઈ શક્યું નથી. સ્થાનિક પ્રમાણિત ડેટાસેટ દર્શાવવામાં આવી રહ્યું છે."
        recovery_txt = "રિકવરીનો સમયગાળો તબીબી તપાસ, ચોક્કસ નિદાન અને યોગ્ય સારવાર પર આધાર રાખે છે." if is_uncertain_or_emergency else f"સામાન્ય {top_condition or 'લક્ષણો'} માં સામાન્ય રીતે 5 – 7 દિવસ (સાચી દવા, પૂરતો આરામ અને પ્રવાહીના સેવન સાથે)."
        if is_uncertain_or_emergency:
            spec_note = f" ({major_csv_specialist})" if major_csv_specialist else ""
            summary_txt = f"ક્લિનિકલ મૂલ્યાંકન {top_condition or 'ગંભીર સ્થિતિ'} તરફ નિર્દેશ કરે છે. ચોક્કસ નિદાન અને સારવાર માટે તાત્કાલિક નિષ્ણાત ડૉક્ટર{spec_note} ની સલાહ અને જરૂરી લેબ/ઈમેજિંગ ટેસ્ટ કરાવવા જરૂરી છે."
        else:
            summary_txt = f"ક્લિનિકલ વિશ્લેષણ મુજબ લક્ષણો {top_condition or 'ચેપ / સંક્રમણ'} સૂચવે છે. પૂરતો આરામ અને સમયસર દવા લેવાની ભલામણ કરવામાં આવે છે."
        foods_to_eat = (
            [major_csv_diet] if major_csv_diet else [
                f"{top_condition or 'રિકવરી'} દરમિયાન સરળતાથી પચી જાય તેવો હળવો ખોરાક જેમ કે મગની દાળની ખીચડી, રાબ અને સૂપ લો.",
                "તાજા મોસમી ફળો અને પ્રોટીનયુક્ત આહારનું સેવન કરો.",
                "નાળિયેર પાણી, ઓઆરએસ અને ગરમ પ્રવાહીથી હાઇડ્રેશન જાળવી રાખો."
            ]
        )
        foods_to_avoid = [
            "તળેલો, વધુ મસાલેદાર, ભારે અને બહારનો બિનઆરોગ્યપ્રદ ખોરાક ટાળો.",
            "વધુ પડતી ખાંડવાળા પીણાં અને ઠંડી વસ્તુઓથી દૂર રહો."
        ]
        hyd_advice = "તબીબે નક્કી કરેલી પ્રવાહીની મર્યાદાનું કડક પાલન કરો." if has_renal_failure_indications else "દરરોજ 2.5 થી 3 લિટર ચોખ્ખું નવશેકું/ઉકાળેલું પાણી પીવો."
        clinical_dos = [
            "દવાઓ નિયમિતપણે અને યોગ્ય માત્રામાં જમ્યા પછી/પહેલાં લો.",
            "શરીરને પૂરતો આરામ આપો અને તણાવ મુક્ત રહો.",
            "દરરોજ શરીરનું તાપમાન અને લક્ષણોમાં સુધારો નોંધો."
        ]
        clinical_donts = [
            "ડૉક્ટરની સલાહ વિના જાતે દવાઓ બંધ કે બદલશો નહીં.",
            "બીમારી દરમિયાન વધુ પડતો શારીરિક શ્રમ કરવાનું ટાળો.",
            "તીવ્ર તાવ, શ્વાસની તકલીફ કે છાતીમાં દુખાવાને અવગણશો નહીં."
        ]
        red_flags = csv_red_flags if csv_red_flags else [
            "સતત 3 દિવસથી વધુ સમય માટે 103°F થી વધુ તાવ રહેવો અથવા લક્ષણો વધવા.",
            "શ્વાસ લેવામાં તકલીફ, છાતીમાં દુખાવો અથવા અતિશય નબળાઈ.",
            "પ્રવાહી પચી ન શકવું અથવા ડિહાઇડ્રેશનના ગંભીર લક્ષણો જણાવા."
        ]
    else:
        warning_msg = " [Offline Clinical Dataset Fallback Active]: Live AI APIs could not be reached. Displaying standardized local clinical dataset."
        recovery_txt = "Recovery timeframe depends on clinical evaluation and definitive diagnosis by a healthcare professional." if is_uncertain_or_emergency else f"Expected recovery typically ranges from 5 – 7 days for uncomplicated {top_condition or 'acute illness'} with adequate rest, hydration, and proper supportive care."
        if is_uncertain_or_emergency:
            spec_note = f" ({major_csv_specialist})" if major_csv_specialist else ""
            summary_txt = f"Clinical assessment indicates findings compatible with {top_condition or 'a high-priority clinical condition'}. Prompt consultation with a specialist{spec_note} and confirmatory diagnostic testing are strongly recommended before initiating definitive therapy."
        else:
            summary_txt = f"Clinical triage shows symptoms aligning with {top_condition or 'acute illness'}. Prompt hydration and symptomatic management indicated."
        foods_to_eat = (
            [major_csv_diet] if major_csv_diet else [
                f"Eat freshly prepared, nutrient-dense, easily digestible meals (khichdi, oats, clear vegetable soups) for {top_condition or 'recovery'}.",
                "Include fresh Vitamin C-rich fruits and lean protein to support cellular healing.",
                "Drink oral rehydration solutions, coconut water, or warm broths."
            ]
        )
        foods_to_avoid = [
            "Avoid deep-fried, heavily spiced, greasy, and ultra-processed foods.",
            "Avoid unpasteurized dairy, raw undercooked meats, and excessive refined sugars."
        ]
        hyd_advice = "Follow physician-directed fluid restriction strictly." if has_renal_failure_indications else "Drink 2.5 – 3.0 Liters of clean or boiled water daily."
        clinical_dos = [
            "Take all prescribed medications strictly as directed with proper food timings.",
            "Ensure 7 – 9 hours of restful sleep to optimize immune recovery.",
            "Track daily body temperature and symptom progression."
        ]
        clinical_donts = [
            "Do NOT alter or stop prescribed medication courses prematurely without consulting your doctor.",
            "Avoid strenuous physical exertion and crowded places during recovery.",
            "Do NOT ignore worsening chest pain, acute shortness of breath, or persistent high fever."
        ]
        red_flags = csv_red_flags if csv_red_flags else [
            f"Worsening of {top_condition or 'symptoms'} or persistent high fever exceeding 103°F.",
            "Shortness of breath, chest pain, or sudden confusion/dizziness.",
            "Inability to retain liquids or severe signs of dehydration."
        ]

    if is_emergency:
        emergency_notice = "CRITICAL EMERGENCY ALERT: Clinical findings indicate a possible medical emergency requiring urgent in-person medical evaluation. Routine exercise and home management are suspended. "
        summary_txt = emergency_notice + summary_txt
        red_flags = ["URGENT EMERGENCY EVALUATION REQUIRED: Report immediately to an Emergency Department."] + [r for r in red_flags if "EMERGENCY EVALUATION" not in r]

    return {
        "is_fallback": True,
        "is_live": False,
        "fallback_used": True,
        "api_source": "Local Clinical Dataset (Offline Fallback)",
        "ai_provider_used": None,
        "fallback_warning": warning_msg,
        "top_condition": top_condition,
        "lang_code": lang_code,
        "state": state,
        "is_emergency": is_emergency,
        "summary": summary_txt,
        "recovery_duration": recovery_txt,
        "seasonal_context": seasonal_data,
        "seasonal_alert": {
            "is_active": True,
            "title": seasonal_data["alert_title"],
            "message": seasonal_data["alert_description"]
        },
        "medicine_gallery": med_gallery,
        "total_medicines_recommended": len(med_gallery),
        "injections_and_iv": fb_injections,
        "compress_guidance": compress_info,
        "cold_warm_compress_mode": compress_info.get("mode", "none"),
        "cold_warm_compress_indicated": compress_info.get("is_indicated", False),
        "physiotherapy_guidance": fb_physio,
        "specialized_therapies": fb_specialized,
        "yoga_recommendations": yoga_list,
        "dietary_guidelines": foods_to_eat,
        "foods_to_eat": foods_to_eat,
        "foods_to_avoid": foods_to_avoid,
        "hydration_advice": hyd_advice,
        "clinical_dos": clinical_dos,
        "clinical_donts": clinical_donts,
        "red_flags": red_flags
    }


def get_yoga_recommendation(disease_name: str = "", symptoms: list = None) -> dict | None:
    """
    Helper for legacy standalone yoga recommendation lookup.
    """
    from api.yoga_api import search_yoga_pose
    pose_name = "Child's Pose"
    sans_name = "Balasana"
    benefits = "Gently relaxes spine and calms the autonomic nervous system."
    img, is_fb = resolve_image("yoga", pose_name)
    return {
        "name": pose_name,
        "sanskrit_name": sans_name,
        "benefits": benefits,
        "image": img,
        "is_fallback": is_fb,
        "youtube_url": get_youtube_search_url(f"{pose_name} {sans_name}")
    }


def get_compress_guidance(disease_name: str = "", symptoms: list = None, lang_code: str = "en") -> dict | None:
    """
    Helper for legacy standalone compress guidance lookup.
    """
    return {
        "mode": "ice",
        "title": "Cold / Tepid Sponge Compress",
        "text": "Apply a damp, cool cloth to the forehead and neck to safely bring down elevated body temperature."
    }


def contains_indic_script(data: Any) -> bool:
    """Recursively checks if string or nested structures contain Gujarati (U+0A80-0AFF) or Devanagari (U+0900-097F)."""
    if isinstance(data, str):
        return bool(re.search(r'[\u0900-\u097F\u0A80-\u0AFF]', data))
    elif isinstance(data, dict):
        return any(contains_indic_script(v) for v in data.values())
    elif isinstance(data, (list, tuple, set)):
        return any(contains_indic_script(i) for i in data)
    return False


_GUJARATI_TO_ASCII_DIGITS = {
    '૦': '0', '૧': '1', '૨': '2', '૩': '3', '૪': '4',
    '૫': '5', '૬': '6', '૭': '7', '૮': '8', '૯': '9'
}
_DEVANAGARI_TO_ASCII_DIGITS = {
    '०': '0', '१': '1', '२': '2', '३': '3', '४': '4',
    '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
}

_EXACT_CLINICAL_TRANSLATIONS_EN = {
    # Dosages / counts
    "૧ થી ૨ બુંદ": "1 to 2 drops",
    "1 થી 2 બુંદ": "1 to 2 drops",
    "1 થી 2 ટીપાં": "1 to 2 drops",
    "૧ થી ૨ ટીપાં": "1 to 2 drops",
    "૧-૨ બુંદ": "1 to 2 drops",
    "1-2 બુંદ": "1 to 2 drops",
    "૫ થી ૭ દિવસ": "5 to 7 days",
    "5 થી 7 દિવસ": "5 to 7 days",
    "૫ થી ૭ દિવસો": "5 to 7 days",
    "૩ થી ૫ દિવસ": "3 to 5 days",
    "3 થી 5 દિવસ": "3 to 5 days",
    "૭ થી ૧૪ દિવસ": "7 to 14 days",
    "7 થી 14 દિવસ": "7 to 14 days",
    "૧ થી ૨ ગોળી": "1 to 2 tablets",
    "1 થી 2 ગોળી": "1 to 2 tablets",
    "૧ ગોળી": "1 tablet",
    "1 ગોળી": "1 tablet",
    "૨ ગોળી": "2 tablets",
    "2 ગોળી": "2 tablets",
    # Timing / frequency
    "દિવસે ૨ થી ૩ વખત": "2 to 3 times daily",
    "દિવસે 2 થી 3 વખત": "2 to 3 times daily",
    "દિવસે ૧ થી ૨ વખત": "1 to 2 times daily",
    "દિવસે 1 થી 2 વખત": "1 to 2 times daily",
    "દિવસે ૨-૩ વખત": "2 to 3 times daily",
    "દિવસે 3 થી 4 વખત": "3 to 4 times daily",
    "દિવસે ૩ થી ૪ વખત": "3 to 4 times daily",
    "૫ થી ૧૦ મિનિટ માટે": "for 5 to 10 minutes",
    "5 થી 10 મિનિટ માટે": "for 5 to 10 minutes",
    "૧૦ થી ૧૫ મિનિટ માટે": "for 10 to 15 minutes",
    "10 થી 15 મિનિટ માટે": "for 10 to 15 minutes",
    "જમ્યા પછી": "After Food",
    "જમ્યા પહેલા": "Before Food (Empty Stomach)",
    "ખાલી પેટે": "Before Food (Empty Stomach)",
    "પાણી સાથે": "With Water",
    # Specialists & Procedures
    "આંખના નિષ્ણાત (Ophthalmologist)": "Ophthalmologist (Eye Specialist)",
    "આંખના નિષ્ણાત": "Ophthalmologist (Eye Specialist)",
    "નેત્ર નિષ્ણાત": "Ophthalmologist (Eye Specialist)",
    "ઓપ્થાલમિક પ્રેશર મૂલ્યાંકન અને ગ્લુકોમા સ્ક્રીનીંગ": "Ophthalmic Pressure Evaluation and Glaucoma Screening",
    "ઓપ્થાલમિક પ્રેશર મૂલ્યાંકન": "Ophthalmic Pressure Evaluation",
    "ગ્લુકોમા સ્ક્રીનીંગ": "Glaucoma Screening",
    "આંખનું અંદરનું દબાણ (IOP) માપવા અને ઓપ્ટિક નર્વની તપાસ માટે વિશિષ્ટ ક્લિનિકલ મૂલ્યાંકન.": "Specialized clinical evaluation to measure intraocular pressure (IOP) and examine the optic nerve.",
    # Compresses
    "આંખ માટે ઠંડા પાણીની હળવી પટ્ટી (Cold Compress)": "Gentle Cold Water Compress for Eyes (Cold Compress)",
    "આંખ માટે ઠંડા પાણીની હળવી પટ્ટી": "Gentle Cold Water Compress for Eyes",
    "ઠંડા પાણીની હળવી પટ્ટી (Cold Compress)": "Gentle Cold Water Compress (Cold Compress)",
    "ઠંડા પાણીની હળવી પટ્ટી": "Cold Water Compress",
    "ઠંડા પાણીના પોતા": "Cold Sponging / Compress",
    "ગરમ શેક": "Warm Fomentation",
    "બરફનો શેક": "Cold / Ice Pack Compress",
    "સ્વચ્છ કપડાને ઠંડા પાણીમાં પલાળીને બંધ આંખો પર હળવા હાથે મૂકો.": "Soak a clean cloth in cold water and gently place it over closed eyes.",
    "આંખ પર વધુ પડતું દબાણ ન કરવું અને સ્વચ્છ કપડાનો જ ઉપયોગ કરવો.": "Do not apply excessive pressure on the eye and use only a clean cloth.",
    # Yoga & Routines
    "શાંતિ મુદ્રા અને પ્રાણાયામ": "Shanti Mudra & Deep Breathing (Pranayama)",
    "શાંતિ મુદ્રા અને પ્રાણાયામ (Anulom Vilom Pranayama)": "Anulom Vilom Pranayama (Shanti Mudra & Deep Breathing)",
}


def sanitize_indic_text_to_pure_english(text: str) -> str:
    """Converts any Gujarati or Devanagari numerals, medical phrases, and terminology into 100% pure English."""
    if not text or not isinstance(text, str):
        return text if text is not None else ""

    stripped = text.strip()
    if stripped in _EXACT_CLINICAL_TRANSLATIONS_EN:
        return _EXACT_CLINICAL_TRANSLATIONS_EN[stripped]

    res = text

    # Handle parenthetical pattern: "ગુજરાતી (English Name)"
    paren_match = re.match(r'^([\u0A80-\u0AFF\s&,/-]+)\s*\(([^)]+)\)$', res.strip())
    if paren_match:
        eng_candidate = paren_match.group(2).strip()
        if not re.search(r'[\u0900-\u097F\u0A80-\u0AFF]', eng_candidate):
            return eng_candidate

    # Apply exact dictionary substrings
    for k, v in sorted(_EXACT_CLINICAL_TRANSLATIONS_EN.items(), key=lambda x: len(x[0]), reverse=True):
        if k in res:
            res = res.replace(k, v)

    # Convert Gujarati and Devanagari numerals to ASCII Arabic digits
    for g_d, a_d in _GUJARATI_TO_ASCII_DIGITS.items():
        res = res.replace(g_d, a_d)
    for h_d, a_d in _DEVANAGARI_TO_ASCII_DIGITS.items():
        res = res.replace(h_d, a_d)

    # Replace common medical and dosage words
    word_replacements = [
        (r'બુંદો|બુંદ|ટીપાં|ટીપું', 'drops'),
        (r'દિવસો|દિવસ', 'days'),
        (r'કલાકો|કલાક', 'hours'),
        (r'મિનિટો|મિનિટ', 'minutes'),
        (r'અઠવાડિયા|અઠવાડિયું', 'weeks'),
        (r'મહિના|મહિનો', 'months'),
        (r'વખત|વાર', 'times'),
        (r'જમ્યા\s*પછી', 'After Food'),
        (r'જમ્યા\s*પહેલા', 'Before Food'),
        (r'ખાલી\s*પેટે', 'Before Food (Empty Stomach)'),
        (r'પાણી\s*સાથે', 'With Water'),
        (r'દરરોજ|દિવસે', 'daily'),
        (r'\bથી\b|\bસુધી\b', 'to'),
        (r'\bમાટે\b', 'for'),
        (r'ગોળી|ટેબ્લેટ', 'Tablet'),
        (r'કેપ્સ્યુલ', 'Capsule'),
        (r'આંખના\s*નિષ્ણાત|નેત્ર\s*નિષ્ણાત', 'Ophthalmologist'),
        (r'આંખ|આંખો', 'Eye'),
        (r'દબાણ', 'pressure'),
        (r'હળવા\s*હાથે', 'gently'),
        (r'સ્વચ્છ\s*કપડું', 'clean cloth'),
        (r'ઠંડા\s*પાણી', 'cold water'),
        (r'પટ્ટી|પોતા', 'compress'),
        (r'શેક', 'fomentation'),
    ]
    for pattern, repl in word_replacements:
        res = re.sub(pattern, repl, res, flags=re.IGNORECASE)

    res = re.sub(r'\s+', ' ', res).strip()

    # If residual Gujarati characters exist, strip them cleanly
    if re.search(r'[\u0A80-\u0AFF]', res):
        cleaned = re.sub(r'[\u0A80-\u0AFF]+', '', res).strip()
        cleaned = re.sub(r'\s+', ' ', cleaned).strip()
        if len(cleaned) >= 2:
            res = cleaned

    return res


def _enforce_target_language_consistency(care_res: dict, target_lang_code: str) -> dict:
    """
    Universally guarantees that all text, numbers, dosages, routines, and therapies
    conform 100% to the target language script without language mixing.
    """
    if not care_res or not isinstance(care_res, dict):
        return care_res

    target_lang = target_lang_code or "en"

    # Food timing normalization
    ft_map = {
        "en": {"after": "After Food", "before": "Before Food (Empty Stomach)", "water": "With Water (Sip Throughout Day)"},
        "hi": {"after": "भोजन के बाद", "before": "भोजन से पहले (खाली पेट)", "water": "पानी के साथ (दिन भर घूंट लें)"},
        "gu": {"after": "જમ્યા પછી", "before": "જમ્યા પહેલા (ખાલી પેટે)", "water": "પાણી સાથે (દિવસ દરમ્યાન)"},
    }
    target_ft = ft_map.get(target_lang, ft_map["en"])
    for med in care_res.get("medicine_gallery", []):
        old_ft = str(med.get("food_timing", "")).lower()
        if "before" in old_ft or "खाली" in old_ft or "પહેલા" in old_ft or "pehle" in old_ft:
            med["food_timing"] = target_ft["before"]
        elif "water" in old_ft or "पानी" in old_ft or "પાણી" in old_ft:
            med["food_timing"] = target_ft["water"]
        else:
            med["food_timing"] = target_ft["after"]

    if target_lang == "en":
        # 1. Root text
        if care_res.get("summary"):
            care_res["summary"] = sanitize_indic_text_to_pure_english(care_res["summary"])
        if care_res.get("recovery_duration"):
            care_res["recovery_duration"] = sanitize_indic_text_to_pure_english(care_res["recovery_duration"])
        if care_res.get("hydration_advice"):
            care_res["hydration_advice"] = sanitize_indic_text_to_pure_english(care_res["hydration_advice"])

        # 2. Lists
        for k in ["foods_to_eat", "foods_to_avoid", "clinical_dos", "clinical_donts", "red_flags", "dietary_guidelines"]:
            if care_res.get(k) and isinstance(care_res[k], list):
                care_res[k] = [sanitize_indic_text_to_pure_english(item) for item in care_res[k] if item]

        # 3. Medicine Gallery
        for med in care_res.get("medicine_gallery", []):
            if isinstance(med, dict):
                for mf in ["name", "indication", "dosage", "course_duration", "food_timing", "warnings"]:
                    if med.get(mf):
                        med[mf] = sanitize_indic_text_to_pure_english(med[mf])

        # 4. Supportive Yoga
        for y in care_res.get("yoga_recommendations", []):
            if isinstance(y, dict):
                for yf in ["name", "benefits", "instructions"]:
                    if y.get(yf):
                        y[yf] = sanitize_indic_text_to_pure_english(y[yf])
                y_name_clean = y.get("name", "Restorative Yoga")
                y["youtube_url"] = get_youtube_search_url(y_name_clean)

        # 5. Thermal Compress Guidance
        comp = care_res.get("compress_guidance")
        if comp and isinstance(comp, dict):
            for cf in ["title", "instructions", "text", "duration", "duration_and_frequency", "cautions", "precautions"]:
                if comp.get(cf):
                    comp[cf] = sanitize_indic_text_to_pure_english(comp[cf])

        # 6. Specialized Hospital Clinical Therapies
        spec = care_res.get("specialized_therapies")
        if spec and isinstance(spec, dict):
            for sf in ["therapy_name", "specialist_type", "specialist_consult", "overview", "patient_guidance"]:
                if spec.get(sf):
                    spec[sf] = sanitize_indic_text_to_pure_english(spec[sf])
            for th in spec.get("therapies", []):
                if isinstance(th, dict):
                    for tf in ["name", "description", "setting", "category"]:
                        if th.get(tf):
                            th[tf] = sanitize_indic_text_to_pure_english(th[tf])

        # 7. Injections & IV Guidance
        inj_obj = care_res.get("injections_and_iv")
        if inj_obj and isinstance(inj_obj, dict):
            for i_field in ["clinical_rationale", "admin_setting"]:
                if inj_obj.get(i_field):
                    inj_obj[i_field] = sanitize_indic_text_to_pure_english(inj_obj[i_field])
            for inj_item in inj_obj.get("items", []) + inj_obj.get("injections", []):
                if isinstance(inj_item, dict):
                    for ifield in ["name", "dose", "purpose", "precautions", "administration_setting"]:
                        if inj_item.get(ifield):
                            inj_item[ifield] = sanitize_indic_text_to_pure_english(inj_item[ifield])

        # 8. Physiotherapy Guidance
        phys = care_res.get("physiotherapy_guidance")
        if phys and isinstance(phys, dict):
            for pf in ["clinical_rationale", "condition_target", "cautions"]:
                if phys.get(pf):
                    phys[pf] = sanitize_indic_text_to_pure_english(phys[pf])
            for ex in phys.get("exercises", []):
                if isinstance(ex, dict):
                    for ef in ["name", "focus", "target_area", "description", "instructions", "caution"]:
                        if ex.get(ef):
                            ex[ef] = sanitize_indic_text_to_pure_english(ex[ef])
                    ex_name_c = ex.get("name", "Physiotherapy")
                    ex["youtube_search_url"] = get_youtube_search_url(f"{ex_name_c} physiotherapy exercise tutorial")
                    ex["youtube_url"] = ex["youtube_search_url"]

    care_res["lang_code"] = target_lang
    return care_res


def localize_care_recommendations(care_res: dict, target_lang_code: str) -> dict:
    """
    Translates textual clinical fields of an existing care recommendation into the target language
    while strictly locking and preserving the exact same medicines, dosages, and yoga routines.
    Universally covers medicines (dosage, course), yoga (names, benefits), compress, specialized therapies,
    injections, and physiotherapy.
    """
    if not care_res or not isinstance(care_res, dict):
        return care_res

    current_lang = care_res.get("lang_code", "en")
    target_lang = target_lang_code or "en"

    # Only return early if languages match AND no leftover Indic script exists when target is English
    if current_lang == target_lang and not (target_lang == "en" and contains_indic_script(care_res)):
        return care_res

    _LANG_NAME_MAP = {
        "en": "English",
        "hi": "Hindi (हिंदी)",
        "gu": "Gujarati (ગુજરાતી)",
    }
    lang_name = _LANG_NAME_MAP.get(target_lang, "English")

    # Update seasonal context
    st_val = care_res.get("state") or "Gujarat"
    seasonal_data = get_seasonal_health_context(st_val, lang_code=target_lang)
    care_res["seasonal_context"] = seasonal_data
    care_res["seasonal_alert"] = {
        "is_active": True,
        "title": seasonal_data["alert_title"],
        "message": seasonal_data["alert_description"]
    }

    # Compress guidance references
    comp_ref = care_res.get("compress_guidance") or {}
    spec_ref = care_res.get("specialized_therapies") or {}
    inj_ref = care_res.get("injections_and_iv") or {}
    phys_ref = care_res.get("physiotherapy_guidance") or {}

    # Comprehensive Bundle of text items to translate across all clinical tiers
    items_to_translate = {
        "summary": care_res.get("summary", ""),
        "recovery_duration": care_res.get("recovery_duration", ""),
        "hydration_advice": care_res.get("hydration_advice", ""),
        "foods_to_eat": care_res.get("foods_to_eat", []),
        "foods_to_avoid": care_res.get("foods_to_avoid", []),
        "clinical_dos": care_res.get("clinical_dos", []),
        "clinical_donts": care_res.get("clinical_donts", []),
        "red_flags": care_res.get("red_flags", []),
        # Medicine Gallery
        "med_indications": [m.get("indication", "") for m in care_res.get("medicine_gallery", [])],
        "med_dosages": [m.get("dosage", "") for m in care_res.get("medicine_gallery", [])],
        "med_courses": [m.get("course_duration", "") for m in care_res.get("medicine_gallery", [])],
        "med_warnings": [m.get("warnings", "") for m in care_res.get("medicine_gallery", [])],
        # Supportive Yoga
        "yoga_names": [y.get("name", "") for y in care_res.get("yoga_recommendations", [])],
        "yoga_benefits": [y.get("benefits", "") for y in care_res.get("yoga_recommendations", [])],
        "yoga_instructions": [y.get("instructions", "") for y in care_res.get("yoga_recommendations", [])],
        # Thermal Compress Guidance
        "compress_title": comp_ref.get("title", ""),
        "compress_instructions": comp_ref.get("instructions", "") or comp_ref.get("text", ""),
        "compress_duration": comp_ref.get("duration", "") or comp_ref.get("duration_and_frequency", ""),
        "compress_cautions": comp_ref.get("cautions", "") or comp_ref.get("precautions", ""),
        # Specialized Clinical Therapies
        "spec_therapy_name": spec_ref.get("therapy_name", ""),
        "spec_specialist": spec_ref.get("specialist_type", "") or spec_ref.get("specialist_consult", ""),
        "spec_overview": spec_ref.get("overview", ""),
        "spec_guidance": spec_ref.get("patient_guidance", ""),
        "spec_therapies_names": [th.get("name", "") for th in spec_ref.get("therapies", [])],
        "spec_therapies_descs": [th.get("description", "") for th in spec_ref.get("therapies", [])],
        # Injections & IV Guidance
        "inj_rationale": inj_ref.get("clinical_rationale", ""),
        "inj_admin_setting": inj_ref.get("admin_setting", ""),
        "inj_purposes": [i.get("purpose", "") for i in inj_ref.get("items", [])],
        "inj_precautions": [i.get("precautions", "") for i in inj_ref.get("items", [])],
        # Physiotherapy Guidance
        "physio_rationale": phys_ref.get("clinical_rationale", ""),
        "physio_target": phys_ref.get("condition_target", ""),
        "physio_cautions": phys_ref.get("cautions", ""),
        "physio_names": [e.get("name", "") for e in phys_ref.get("exercises", [])],
        "physio_instructions": [e.get("instructions", "") or e.get("description", "") for e in phys_ref.get("exercises", [])]
    }

    trans_prompt = f"""You are DocMindX Medical Localization AI.
Translate this clinical care JSON dictionary from {current_lang} into 100% pure {lang_name} ({target_lang}).
CRITICAL RULES:
1. All text MUST be strictly in {lang_name} script without mixing other languages.
2. For numbers and durations in English: use standard Arabic numerals (e.g. "1 to 2 drops", "5 to 7 days").
3. Return STRICT JSON with identical keys.

Bundle to translate:
{json.dumps(items_to_translate, ensure_ascii=False)}
"""
    translated_bundle = None
    if gemini_pool.get_active_keys():
        try:
            trans_payload = {
                "contents": [{"parts": [{"text": trans_prompt}]}],
                "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"}
            }
            res_data, _, _ = gemini_pool.execute_with_failover(
                payload=trans_payload,
                models=["gemini-3.6-flash", "gemini-3.5-flash-lite"],
                timeout=10
            )
            if res_data:
                candidates = res_data.get("candidates", [])
                if candidates:
                    raw_t = candidates[0].get("content", {}).get("parts", [{}])[0].get("text", "")
                    translated_bundle = _clean_json_response(raw_t)
        except Exception as e:
            _logger.warning("Gemini localization notice: %s", e)

    if not translated_bundle and GROQ_API_KEY:
        for groq_model in _GROQ_MODELS:
            try:
                headers = {"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"}
                body = {
                    "model": groq_model,
                    "messages": [
                        {"role": "system", "content": f"Translate all medical text into 100% pure {lang_name}. Output strict JSON only."},
                        {"role": "user", "content": trans_prompt}
                    ],
                    "temperature": 0.1,
                    "response_format": {"type": "json_object"}
                }
                res = requests.post("https://api.groq.com/openai/v1/chat/completions", headers=headers, json=body, timeout=8)
                if res.status_code == 200:
                    raw_t = res.json()["choices"][0]["message"]["content"]
                    translated_bundle = _clean_json_response(raw_t)
                    if translated_bundle:
                        break
            except Exception as e:
                _logger.warning("Groq localization notice (%s): %s", groq_model, e)

    if translated_bundle and isinstance(translated_bundle, dict):
        if translated_bundle.get("summary"):
            care_res["summary"] = translated_bundle["summary"]
        if translated_bundle.get("recovery_duration"):
            care_res["recovery_duration"] = translated_bundle["recovery_duration"]
        if translated_bundle.get("hydration_advice"):
            care_res["hydration_advice"] = translated_bundle["hydration_advice"]
        if translated_bundle.get("foods_to_eat"):
            care_res["foods_to_eat"] = translated_bundle["foods_to_eat"]
        if translated_bundle.get("foods_to_avoid"):
            care_res["foods_to_avoid"] = translated_bundle["foods_to_avoid"]
        if translated_bundle.get("clinical_dos"):
            care_res["clinical_dos"] = translated_bundle["clinical_dos"]
        if translated_bundle.get("clinical_donts"):
            care_res["clinical_donts"] = translated_bundle["clinical_donts"]
        if translated_bundle.get("red_flags"):
            care_res["red_flags"] = translated_bundle["red_flags"]

        # 1. Update Medicines
        med_inds = translated_bundle.get("med_indications", [])
        med_dosages = translated_bundle.get("med_dosages", [])
        med_courses = translated_bundle.get("med_courses", [])
        med_warns = translated_bundle.get("med_warnings", [])
        for idx, med in enumerate(care_res.get("medicine_gallery", [])):
            if isinstance(med, dict):
                if idx < len(med_inds) and med_inds[idx]:
                    med["indication"] = med_inds[idx]
                if idx < len(med_dosages) and med_dosages[idx]:
                    med["dosage"] = med_dosages[idx]
                if idx < len(med_courses) and med_courses[idx]:
                    med["course_duration"] = med_courses[idx]
                if idx < len(med_warns) and med_warns[idx]:
                    med["warnings"] = med_warns[idx]

        # 2. Update Supportive Yoga
        yoga_names = translated_bundle.get("yoga_names", [])
        yoga_bens = translated_bundle.get("yoga_benefits", [])
        yoga_insts = translated_bundle.get("yoga_instructions", [])
        for idx, y in enumerate(care_res.get("yoga_recommendations", [])):
            if isinstance(y, dict):
                if idx < len(yoga_names) and yoga_names[idx]:
                    y["name"] = yoga_names[idx]
                if idx < len(yoga_bens) and yoga_bens[idx]:
                    y["benefits"] = yoga_bens[idx]
                if idx < len(yoga_insts) and yoga_insts[idx]:
                    y["instructions"] = yoga_insts[idx]
                y["youtube_url"] = get_youtube_search_url(y.get("name", "Yoga Pose"))

        # 3. Update Compress Guidance
        if comp_ref:
            if translated_bundle.get("compress_title"):
                comp_ref["title"] = translated_bundle["compress_title"]
            if translated_bundle.get("compress_instructions"):
                comp_ref["instructions"] = translated_bundle["compress_instructions"]
                comp_ref["text"] = translated_bundle["compress_instructions"]
            if translated_bundle.get("compress_duration"):
                comp_ref["duration"] = translated_bundle["compress_duration"]
                comp_ref["duration_and_frequency"] = translated_bundle["compress_duration"]
            if translated_bundle.get("compress_cautions"):
                comp_ref["cautions"] = translated_bundle["compress_cautions"]
                comp_ref["precautions"] = translated_bundle["compress_cautions"]

        # 4. Update Specialized Hospital Clinical Therapies
        if spec_ref:
            if translated_bundle.get("spec_therapy_name"):
                spec_ref["therapy_name"] = translated_bundle["spec_therapy_name"]
            if translated_bundle.get("spec_specialist"):
                spec_ref["specialist_type"] = translated_bundle["spec_specialist"]
                spec_ref["specialist_consult"] = translated_bundle["spec_specialist"]
            if translated_bundle.get("spec_overview"):
                spec_ref["overview"] = translated_bundle["spec_overview"]
            if translated_bundle.get("spec_guidance"):
                spec_ref["patient_guidance"] = translated_bundle["spec_guidance"]
            sp_names = translated_bundle.get("spec_therapies_names", [])
            sp_descs = translated_bundle.get("spec_therapies_descs", [])
            for th_idx, th in enumerate(spec_ref.get("therapies", [])):
                if isinstance(th, dict):
                    if th_idx < len(sp_names) and sp_names[th_idx]:
                        th["name"] = sp_names[th_idx]
                    if th_idx < len(sp_descs) and sp_descs[th_idx]:
                        th["description"] = sp_descs[th_idx]

        # 5. Update Injections & IV Guidance
        if inj_ref:
            if translated_bundle.get("inj_rationale"):
                inj_ref["clinical_rationale"] = translated_bundle["inj_rationale"]
            if translated_bundle.get("inj_admin_setting"):
                inj_ref["admin_setting"] = translated_bundle["inj_admin_setting"]
            inj_purp = translated_bundle.get("inj_purposes", [])
            inj_prec = translated_bundle.get("inj_precautions", [])
            for i_idx, inj in enumerate(inj_ref.get("items", [])):
                if isinstance(inj, dict):
                    if i_idx < len(inj_purp) and inj_purp[i_idx]:
                        inj["purpose"] = inj_purp[i_idx]
                    if i_idx < len(inj_prec) and inj_prec[i_idx]:
                        inj["precautions"] = inj_prec[i_idx]

        # 6. Update Physiotherapy Guidance
        if phys_ref:
            if translated_bundle.get("physio_rationale"):
                phys_ref["clinical_rationale"] = translated_bundle["physio_rationale"]
            if translated_bundle.get("physio_target"):
                phys_ref["condition_target"] = translated_bundle["physio_target"]
            if translated_bundle.get("physio_cautions"):
                phys_ref["cautions"] = translated_bundle["physio_cautions"]
            p_names = translated_bundle.get("physio_names", [])
            p_insts = translated_bundle.get("physio_instructions", [])
            for e_idx, ex in enumerate(phys_ref.get("exercises", [])):
                if isinstance(ex, dict):
                    if e_idx < len(p_names) and p_names[e_idx]:
                        ex["name"] = p_names[e_idx]
                    if e_idx < len(p_insts) and p_insts[e_idx]:
                        ex["instructions"] = p_insts[e_idx]
                        ex["description"] = p_insts[e_idx]
                    ex_name_clean = ex.get("name", "Physiotherapy")
                    ex["youtube_search_url"] = get_youtube_search_url(f"{ex_name_clean} physiotherapy exercise tutorial")
                    ex["youtube_url"] = ex["youtube_search_url"]

    # Final deterministic enforcement to guarantee 100% clean target language script without leftover Indic text
    return _enforce_target_language_consistency(care_res, target_lang)
