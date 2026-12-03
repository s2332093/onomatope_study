# main.py
# オノマトペ学習支援システム
#   A: 素性の知識10分 → 前接条件の知識10分 → 各語のフェーズ1〜3。
#     /                       出題対象6語の一覧（語を選ぶのはここだけ）
#     /word/{id}              その語の学習マップ（3フェーズの現在地）
#     /word/{id}/f1/1〜5      フェーズ1：意味 → 音の形 → 継続性 → 動作性 → 意志性
#     /word/{id}/f1/done      フェーズ1のまとめ（カテゴリー確定）
#     /reference             素性の知識（10分）
#     /reference/grammar     素性の知識のあと：前接条件の知識（10分）
#     /word/{id}/f2           フェーズ2：線結び
#     /word/{id}/f3           フェーズ3：例文の練習
#     /word/{id}/complete     この語の学習完了
#   語に紐づかない補助：/reference
#
# 2026-09 改修の中心：
#   表現形式の前接条件を素性の集合として持ち、○×の判定と誤答フィードバックを
#   「どの素性が条件を満たさないか」から自動生成する（feedback engine）。
import random
import json
import uuid
import math
import study_logging
import research
import hashlib
import learning_state
import deferred_logging
from urllib.parse import urlencode
from fastapi import FastAPI, Request, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

import init_db
from database import load_all

app = FastAPI()
templates = Jinja2Templates(directory="templates")


def feedback_lines(value):
    """Keep feedback readable with short, escaped text lines."""
    return str(value).replace("、", "，").replace("。", "．").replace("，", "，\n").replace("．", "．\n").strip()


templates.env.filters["feedback_lines"] = feedback_lines
app.mount("/static", StaticFiles(directory="static"), name="static")
research.install(app, templates)
deferred_logging.install(app, templates)

# Neutral participant URLs map to stable researcher-only group names.
STUDY_GROUPS = {"/a": "experiment", "/b": "control"}
LEGACY_PREFIXES = {"/experiment": "/a", "/control": "/b"}

# Group is carried in the URL, so tabs in different groups cannot overwrite it.
@app.middleware("http")
async def study_context(request: Request, call_next):
    path = request.scope["path"]
    legacy = next((p for p in LEGACY_PREFIXES
                   if path == p or path.startswith(p + "/")), "")
    if legacy:
        target = LEGACY_PREFIXES[legacy] + (path[len(legacy):] or "/")
        return RedirectResponse(target + ("?" + request.url.query if request.url.query else ""), status_code=307)
    prefix = next((p for p in STUDY_GROUPS
                   if path == p or path.startswith(p + "/")), "")
    if not prefix and not path.startswith("/static/"):
        return RedirectResponse("/a" + path +
                                ("?" + request.url.query if request.url.query else ""), status_code=307)
    request.scope["study_prefix"] = prefix
    if prefix:
        request.scope["path"] = path[len(prefix):] or "/"
        request.scope["raw_path"] = request.scope["path"].encode()
    # Retired supplementary exercises return home, including submissions from old tabs.
    current_path = request.scope["path"]
    if prefix == "/a" and (current_path == "/drill" or current_path.startswith("/drill/")
                           or current_path in ("/phase1/drill", "/phase2/drill")):
        response = RedirectResponse(prefix + "/", status_code=303)
        response.headers["Cache-Control"] = "no-store"
        return response
    cookie_name = "study_participant"
    participant = request.cookies.get(cookie_name, "")
    try:
        participant = str(uuid.UUID(participant))
    except (ValueError, AttributeError):
        participant = str(uuid.uuid4())
    if research.REQUIRE_NAME and prefix:
        participant = research.identity(request) or str(uuid.uuid4())
    request.state.participant = participant
    request.state.study_group = STUDY_GROUPS.get(prefix, "")
    request.state.study_label = {"/a": "A", "/b": "B"}.get(prefix, "")
    current_path = request.scope["path"]
    request.state.form_attempt_id = str(uuid.uuid4())
    request.state.require_name = research.REQUIRE_NAME
    request.state.answer_receipt = request.cookies.get("study_receipt_" + request.state.study_label.lower(), "")
    request.state.participant_name = None
    if prefix and not current_path.startswith("/research") and current_path != "/registration" and research.REQUIRE_NAME:
        request.state.participant_name = study_logging.participant_name(participant) if research.identity(request) else None
        if not request.state.participant_name:
            if current_path.startswith("/api/"):
                from fastapi.responses import JSONResponse
                return JSONResponse({"error": "registration required"}, status_code=401)
            return research.private(RedirectResponse(prefix + "/registration?" + urlencode({"next":path}),status_code=303))
    if request.state.study_group == "control":
        import re
        allowed_path = request.scope["path"] in ("/", "/knowledge", "/api/events", "/api/finish", "/finish", "/registration") or re.fullmatch(r"/word/[^/]+(?:/meaning/check|/f3(?:/check)?|/complete)?", request.scope["path"])
        if not allowed_path:
            return HTMLResponse('このページは今回の学習内容に含まれません。<a href="/b/">ホームへ</a>', status_code=404)
    if prefix and research.REQUIRE_NAME and request.method == "POST" and current_path.startswith(("/word/", "/drill/")):
        await request.body()
        learner_form = await request.form()
        if learner_form.get("_study_participant") != participant:
            from fastapi.responses import JSONResponse
            if "application/json" in request.headers.get("accept", ""):
                return JSONResponse({"error":"participant changed", "message":"利用者が変わりました。画面を読み込み直してください。"},status_code=409)
            return research.private(HTMLResponse('利用者が変わりました。画面を読み込み直してください。<a href="'+prefix+'/">ホームから開き直す</a>',status_code=409))
    if request.state.study_group == "experiment" and current_path.startswith("/word/"):
        parts = current_path.strip('/').split('/')
        if len(parts) >= 2 and parts[1] in WORD_BY_ID:
            course = course_progress(request)
            blocked = None
            if len(parts) >= 3 and parts[2] in ('f2', 'f3', 'complete') and parts[1] not in course['phase1_words']:
                blocked = f'/word/{parts[1]}/f1/1'
            if blocked:
                return RedirectResponse(prefix + blocked, status_code=303)
    if request.state.study_group == "control" and current_path.startswith("/word/iraira/"):
        if current_path.split('/')[3] in ('f3', 'complete') and not learner_state(request, 'iraira').get('meaning_passed'):
            return RedirectResponse(prefix + '/word/iraira', status_code=303)
    submission = None
    if prefix and request.method == "POST" and request.scope["path"].endswith("/check"):
        # Save submitted selections, never arbitrary form text or personal information.
        await request.body()
        form = await request.form()
        choices = {k: str(v)[:200] for k, v in form.multi_items()
                   if k == "choice" or k.startswith(("choice_", "opt_keys_", "spec_", "q_", "condition_")) or k in EXPR_BY_KEY}
        result = {"answers": choices, "curriculum_version": "2026-12-02-progression"}
        parts = request.scope["path"].strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "word" and parts[1] in WORD_BY_ID:
            word = WORD_BY_ID[parts[1]]
            result['demo_word'] = is_demo_word(word)
            cat = get_category(word)
            if parts[2] == "meaning":
                result["correct"] = choices.get("choice") == word["id"]
            elif parts[2] == "f1" and parts[3:5] in (["2", "kind"], ["4", "kind"]) and len(parts) == 6:
                result["correct"] = choices.get("choice") == cat["kind"]
            elif parts[2] == "f1" and len(parts) == 5 and parts[3].isdigit() and 1 <= int(parts[3]) <= 5:
                result["correct"] = chain_feedback(word, int(parts[3]), choices.get("choice", ""))["ok"]
            elif parts[2] == "f2":
                condition_drill = len(parts) == 6 and parts[3] == "conditions"
                if not condition_drill:
                    if is_demo_word(word):
                        result["demo_autofill_used"] = form.get("demo_autofill_used") == "1"
                        if parts[3:5] == ['autofill', 'check']:
                            result['grading_scope'] = 'demo_autofill'
                    result["correct_by_expression"] = {e["key"]: (choices.get(e["key"]) == "○") == expr_combines(cat, e) for e in EXPRESSIONS}
                result["correct_by_condition"] = {r["id"]: r["ok"] for r in grade_conditions(form, parts[4] if condition_drill else None)[1]}
                if condition_drill:
                    result["grading_scope"] = "conditions:" + parts[4]
            elif parts[2] == "f3":
                result["correct_by_question"] = {str(q["ord"]): choices.get(f'choice_{q["ord"]}') == q["correct_key"] for q in PRACTICE.get(word["id"], [])}
        elif request.scope["path"] == "/drill/features/check":
            graded, _ = grade_feature_questions(form)
            result["correct_by_question"] = {str(i+1):r["ok"] for i,r in enumerate(graded)}
        elif request.scope["path"] == "/drill/expressions/check":
            checks = {}
            for key in choices:
                if not key.startswith("spec_"):
                    continue
                i = key[5:]; spec = choices[key]; choice = choices.get("choice_"+i, "")
                e = EXPR_BY_KEY.get(spec[2:])
                if e and spec.startswith("x:"):
                    checks[i] = choice == e["cond_text"]
                elif e and spec.startswith("y:"):
                    chosen = get_word(choice)
                    checks[i] = bool(chosen) and expr_combines(get_category(chosen), e)
            result["correct_by_question"] = checks
        source = str(form.get("_study_path", ""))[:300].split("?",1)[0]
        if not source.startswith(prefix + "/") or source.startswith("//"):
            source = path.removesuffix("/check")
        result["source_path"] = source
        def metric(key):
            try:
                value = float(form.get(key,0))
                return max(0,min(value,86400000)) if math.isfinite(value) else 0
            except (ValueError,TypeError):
                return 0
        elapsed = metric("_study_elapsed_ms")
        result["active_ms"] = min(metric("_study_active_ms"), elapsed)
        result["click_count"] = min(metric("_study_click_count"),100000)
        page_id = str(form.get("_study_page_id", ""))[:80]
        attempt_id = str(form.get("attempt_id", ""))[:120] or str(uuid.uuid4())
        # The same POST refreshed/retried is one attempt; a changed answer is distinct.
        fingerprint = hashlib.sha256(json.dumps(choices,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
        submission = (result, participant + ":" + request.state.study_group + ":answer:" + attempt_id + ":" + fingerprint, page_id, elapsed)
    if submission:
        result, event_id, page_id, elapsed = submission
        request.state.answer_receipt = deferred_logging.receipt(participant,request.state.study_group,path,result,event_id,page_id,elapsed)
    response = await call_next(request)
    if submission and response.status_code < 400:
        result, event_id, page_id, elapsed = submission
        response.headers['X-Study-Receipt'] = request.state.answer_receipt
        if 300<=response.status_code<400:
            response.set_cookie('study_receipt_'+request.state.study_label.lower(),request.state.answer_receipt,
                                httponly=False,samesite='lax',secure=research.secure_cookie(request),max_age=600)
    elif request.state.answer_receipt and response.status_code==200:
        response.delete_cookie('study_receipt_'+request.state.study_label.lower())
    if prefix and request.scope["path"].startswith("/research"):
        research.private(response)
    elif prefix:
        response.headers["Cache-Control"] = "no-store"
    location = response.headers.get("location", "")
    if prefix and location.startswith("/") and not any(location == p or location.startswith(p + "/") for p in (*STUDY_GROUPS, "/static")):
        response.headers["location"] = prefix + location
    if prefix:
        response.set_cookie(cookie_name, participant, httponly=True, samesite="lax",
                            secure=request.url.scheme == "https", max_age=60*60*24*30)
    return response

# ---- 起動時：DB が無い／古ければ作り直してから読み込む ----
#   init_db.py の学習データを直して onomatopoeia.db を更新し忘れても、
#   ここで指紋が食い違うので自動的に作り直される。
#   そのとき研究資料との整合性チェック（80セル照合など）も必ず走り、
#   一致しなければ起動が止まる＝デプロイが失敗する。
init_db.ensure_current()

DB = load_all()

WORDS        = DB["words"]
WORD_BY_ID   = DB["word_by_id"]
CATEGORIES   = DB["categories"]
CAT_BY_ID    = DB["cat_by_id"]
EXPRESSIONS  = DB["expressions"]
EXPR_BY_KEY  = DB["expr_by_key"]
EXPR_GROUPS  = DB["expr_groups"]
CAT_EXPRS    = DB["cat_exprs"]
PHON_DEFS    = DB["phon_defs"]
PHON_BY_KEY  = DB["phon_by_key"]
KNOWLEDGE    = DB["knowledge"]
PRACTICE     = DB["practice"]
STAGE_GUIDES    = DB["stage_guides"]
CONTRAST_PAIRS  = DB["contrast_pairs"]
WORKED_EXAMPLES = DB["worked_examples"]
WORKED_STEPS    = DB["worked_steps"]

# =====================================================================
#  素性のラベル表示
# =====================================================================
FEATURE_NAME = {"continuity": "継続性", "action": "動作性", "volition": "意志性"}
CONDITION_OPTIONS = {
    "continuity": [("plus", "＋"), ("result", "変化結果の＋"), ("minus", "ー"), ("none", "制限なし")],
    "action": [("high", "高"), ("mid", "中"), ("low", "低"), ("none", "制限なし")],
    "volition": [("plus", "＋"), ("none", "制限なし")],
}
CONDITION_FIELDS = {"continuity": "req_cont", "action": "req_act", "volition": "req_vol"}


def grade_conditions(form, expression_key=None):
    answers, results = {}, []
    for e in EXPRESSIONS:
        if expression_key is not None and e["key"] != expression_key:
            continue
        for fkey, options in CONDITION_OPTIONS.items():
            key = e["key"] + "_" + fkey
            selected = [value for code, value in options if form.get(f"condition_{key}_{code}") == value]
            answers[key] = selected
            expected = set(e[CONDITION_FIELDS[fkey]].split("|")) if e[CONDITION_FIELDS[fkey]] else {"制限なし"}
            results.append({"id": key, "label": e["label"], "feature": FEATURE_NAME[fkey], "feature_key": fkey,
                            "selected": "・".join(selected) or "未選択", "ok": set(selected) == expected})
    return answers, results


def checked_condition_values(answers, expression_key):
    return {feature: answers.get(expression_key + '_' + feature, []) for feature in FEATURE_NAME}


def pending_matching_conditions(state, form):
    """Require an individual successful check of the current values in this lesson."""
    answers, results = grade_conditions(form)
    same_session = bool(state.get('matching_session')) and form.get('_study_matching_session') == state['matching_session']
    confirmed = state.get('matching_condition_checks', {}) if same_session else {}
    return [e['key'] for e in EXPRESSIONS
            if confirmed.get(e['key']) != checked_condition_values(answers, e['key'])
            or not all(r['ok'] for r in results if r['id'].startswith(e['key'] + '_'))]

CONT_LABEL = {"＋": "＋継続性", "変化結果の＋": "＋変化結果の継続性", "ー": "ー継続性"}
VOL_LABEL  = {"＋": "＋意志性", "ー": "ー意志性", "関与しない": "意志性は関与しない"}


def val_label(fkey: str, value: str) -> str:
    """素性値を学習者向けの表記にする"""
    if fkey == "continuity":
        return CONT_LABEL.get(value, value)
    if fkey == "action":
        return f"動作性（{value}）"
    return VOL_LABEL.get(value, value)


def req_label(fkey: str, allowed) -> str:
    """前接条件（許容値のリスト）を学習者向けの表記にする"""
    if fkey == "continuity":
        return " または ".join(CONT_LABEL.get(v, v) for v in allowed)
    if fkey == "action":
        return "動作性（" + "・".join(allowed) + "）"
    return " または ".join(VOL_LABEL.get(v, v) for v in allowed)


# 素性ごとの一般的な考え方（ドリル・Step2 の解説で使用）
FEATURE_EXPLAINS = {
    "continuity": "継続性は図のイメージで判断します（＋：続く／変化結果の＋：変化後の結果が残る／ー：一瞬）。",
    "action": "感情・感覚では、一瞬の変化か続く状態かを区別します。動作では、具体的な動きや力の抜け方も手がかりにします。",
    "volition": "自分の意志で行える動き・行為なら「＋」、自分の意志で起こすものではない気持ち・感覚・状態は「ー」です。",
}

WHY_COL = {"continuity": "why_cont", "action": "why_act", "volition": "why_vol"}
REQ_COL = {"continuity": "req_cont", "action": "req_act", "volition": "req_vol"}
PRED_COL = {"continuity": "pred_cont", "action": "pred_act"}

# Step2 の3素性の選択肢
FEATURE_DEFS = [
    {"key": "continuity", "name": "継続性",
     "desc": "状態・動作が時間幅をもって続くか（図を参考に）",
     "options": ["＋", "変化結果の＋", "ー"]},
    {"key": "action", "name": "動作性",
     "desc": "動き・行為としての強さ",
     "options": ["高", "中", "低"]},
    {"key": "volition", "name": "意志性",
     "desc": "自分の意志で行えるか",
     "options": ["＋", "ー"]},
]


def profile_str(cat):
    """カテゴリの素性を短い表記にする"""
    return (f'{CONT_LABEL[cat["continuity"]]}・動作性（{cat["action"]}）・'
            f'{VOL_LABEL[cat["volition"]]}')


# =====================================================================
#  フィードバックエンジン
#    「どの素性が条件を満たすか／満たさないか」を計算し、説明文を組み立てる
# =====================================================================
def expr_checks(cat, e):
    """カテゴリー cat と表現形式 e の素性照合。条件が空の素性は対象外。"""
    checks = []
    for fkey in ("continuity", "action", "volition"):
        allowed = [v for v in e[REQ_COL[fkey]].split("|") if v]
        if not allowed:
            continue
        checks.append({
            "key": fkey,
            "name": FEATURE_NAME[fkey],
            "req": req_label(fkey, allowed),
            "actual": val_label(fkey, cat[fkey]),
            "ok": cat[fkey] in allowed,
            "why": e[WHY_COL[fkey]],
        })
    return checks


def expr_combines(cat, e):
    return all(c["ok"] for c in expr_checks(cat, e))


def expr_feedback(word, cat, e):
    """語 × 表現形式 のフィードバックを組み立てる。

    戻り値:
      ok        … 結びつくか
      checks    … 素性ごとの照合結果
      headline  … 結論の一文
      lines     … 素性ごとの説明（満たす／満たさない）
      no_cond   … 前接条件が「不問」の形式か
    """
    checks = expr_checks(cat, e)
    ok = all(c["ok"] for c in checks)

    if not checks:
        return {
            "ok": True, "checks": [], "no_cond": True,
            "headline": f'「〜{e["label"]}」は前接条件がなく、どの素性のオノマトペにも付きます。',
            "lines": [f'「〜{e["label"]}」は{e["phase"]}を表し、完遂・不本意の意味を添えるだけなので、'
                      f'素性による制限がありません。ー継続性の語（いらっ・ずきっ など）が'
                      f'結びつける形は、事実上これだけです。'],
        }

    lines = []
    for c in checks:
        if c["ok"]:
            lines.append(f'{c["name"]}：「〜{e["label"]}」は〈{c["req"]}〉を必要とし、'
                         f'「{word["word"]}」は〈{c["actual"]}〉→ 満たす ○')
        else:
            msg = (f'{c["name"]}：「〜{e["label"]}」は〈{c["req"]}〉を必要としますが、'
                   f'「{word["word"]}」は〈{c["actual"]}〉→ 満たさない ×')
            if c["why"]:
                msg += f'　{c["why"]}'
            lines.append(msg)

    if ok:
        headline = (f'必要な素性をすべて満たすので、「{word["word"]}〜{e["label"]}」は結びつきます。')
    else:
        ng = "・".join(c["name"] for c in checks if not c["ok"])
        headline = (f'{ng}が条件を満たさないので、「{word["word"]}〜{e["label"]}」は結びつきません。')

    return {"ok": ok, "checks": checks, "no_cond": False,
            "headline": headline, "lines": lines}


def feature_reason(word, fkey):
    """Explain the target feature using its kind; continuity alone does not fix action."""
    cat = get_category(word)
    emotional = cat["kind"] == "感情・感覚"
    value = cat[fkey]
    if fkey == "continuity":
        subject = "気持ち・感覚" if emotional else "動き・様子"
        reason = {
            "＋": f'{subject}が時間幅をもって続くため、継続性は「＋」です。',
            "変化結果の＋": f'{subject}が変化した後の状態が残るため、変化結果の継続性は「＋」です。',
            "ー": f'{subject}の変化が一瞬で成立するため、継続性は「ー」です。',
        }[value]
    elif fkey == "action":
        if emotional:
            reason = ("気持ち・感覚の一瞬の強い変化を表すため、動作性は「高」です。"
                      if value == "高" else "時間幅のある気持ち・感覚の状態を表すため、動作性は「中」です。")
        else:
            reason = {
                "高": "動きが続くことに加え、具体的な身体の動きを表すため、動作性は「高」です。",
                "中": "動きが激しくなく、続く表情・状態を表すため、動作性は「中」です。",
                "低": "積極的な動きが弱く、ゆるやかな様子を表すため、動作性は「低」です。",
            }[value]
    else:
        if emotional:
            reason = "意志では起こせない気持ち・感覚を表すため、意志性は「ー」です。"
        else:
            reason = {
                "＋": "自分でその動作・過ごし方を選べるため、意志性は「＋」です。",
                "ー": "自分の意志で起こす行為として扱わないため、意志性は「ー」です。",
                "関与しない": "状況への反応で起こる動きとして扱うため、意志性は「関与しない」です。",
            }[value]
    return f'「{word["word"]}」は、{reason}'


def feature_feedback(word, fkey):
    """素性1つぶんのフィードバック（Step2・素性ドリルで使う）"""
    cat = CAT_BY_ID[word["category_id"]]
    return {
        "correct_value": cat[fkey],
        "correct_label": val_label(fkey, cat[fkey]),
        "why": feature_reason(word, fkey),
        "general": FEATURE_EXPLAINS[fkey],
    }


# =====================================================================
#  補助関数
# =====================================================================
def get_word(word_id: str):
    return WORD_BY_ID.get(word_id)


def get_category(word):
    return CAT_BY_ID[word["category_id"]]




def fixed_options(options, position=0):
    """Use a fixed lesson position so answers do not always occupy the first slot."""
    options = list(options)
    if not options:
        return options
    offset = position % len(options)
    return options[offset:] + options[:offset]


def meaning_options(word, n=4):
    """意味の選択肢は内容・順番とも固定し，両群で共用する．"""
    kind = CAT_BY_ID[word["category_id"]]["kind"]
    same_cat = [w for w in WORDS if w["id"] != word["id"]
                and w["category_id"] == word["category_id"]]
    same_kind = [w for w in WORDS if w["id"] != word["id"]
                 and w["category_id"] != word["category_id"]
                 and CAT_BY_ID[w["category_id"]]["kind"] == kind]
    others = [w for w in WORDS if w["id"] != word["id"]
              and CAT_BY_ID[w["category_id"]]["kind"] != kind]

    distractors = same_cat[:min(2, n - 1)]
    for pool in (same_kind, others):
        need = (n - 1) - len(distractors)
        if need <= 0:
            break
        distractors += pool[:need]

    opts = [{"text": word["meaning"], "src": word["id"]}]
    opts += [{"text": d["meaning"], "src": d["id"]} for d in distractors]
    return fixed_options(opts, WORDS.index(word))






# =====================================================================
#  トップページ
# =====================================================================
def home_word_rows():
    # Preserve the existing first-row swap; no classification is shown.
    rows = [WORDS[i:i + 2] for i in range(0, len(WORDS), 2)]
    rows[0].reverse()
    return rows


def is_demo_word(word):
    return word['id'] == 'iraira'


def course_progress(request, refresh=False):
    cached = getattr(request.state, 'course_progress_cache', None)
    if cached is not None and not refresh:
        return cached
    pid, group = request.state.participant, request.state.study_group
    state = learning_state.read(pid, group, '__course__')
    done = learning_state.phase1_words(pid, group) & set(WORD_BY_ID)
    result = dict(features_known=bool(state.get('features_known')),
                  grammar_known=bool(state.get('grammar_known')),
                  phase1_words=done, total=len(WORDS))
    request.state.course_progress_cache = result
    return result


def confirm_feature(request, word_id, step, accepted):
    if accepted:
        update_learner(request, word_id, lambda s: s.setdefault('feature_confirmed', {}).update({str(step): True}))


def valid_feature_choice(word, k, choice):
    if k == 1:
        return choice in WORD_BY_ID
    if k == 2:
        return choice in PHON_BY_KEY
    return choice in FEATURE_FIGS[{3: 'continuity', 4: 'action', 5: 'volition'}[k]]


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse(request, "control_index.html" if request.state.study_group == "control" else "index.html", {
        "total": len(WORDS), "chain": CHAIN, "words": WORDS,
        "word_rows": home_word_rows(),
        "completed_words": learning_state.completed_words(request.state.participant, request.state.study_group),
        "course": course_progress(request) if request.state.study_group == 'experiment' else None,
    })


@app.get("/knowledge", response_class=HTMLResponse)
async def control_knowledge(request: Request):
    if request.state.study_group != "control":
        return RedirectResponse("/reference", status_code=303)
    lessons = [{
        "word": w,
        "expressions": [e for e in EXPRESSIONS if e["key"] in CAT_EXPRS.get(w["category_id"], set())],
    } for w in WORDS]
    return templates.TemplateResponse(request, "control_knowledge.html", {"lessons": lessons})


# =====================================================================
#  フェーズ1：素性の学習
# =====================================================================
PHON_PREDICTION_REASONS = {
    "repeat": {
        "continuity": "同じ音のくり返しが、動きや状態の持続を表す手がかりになります。",
        "action": "この音の形だけでは決まりません。語の意味や場面から判断します。",
    },
    "repeat_var": {
        "continuity": "不規則なくり返しが、動きや状態の持続を表す手がかりになります。",
        "action": "不規則なくり返しから、乱れた大きな動きを予測します。",
    },
    "qri": {
        "continuity": "「っ」の区切れと「り」の余韻から、変化のあとに結果の状態が残ることを予測します。",
        "action": "変化と、そのあとに残る気持ち・状態を表すものが多い形です。",
    },
    "nri": {
        "continuity": "「ん」のゆるやかな響きから、状態の持続を予測します。",
        "action": "ゆったりした、動きの少ない状態を予測します。",
    },
    "q": {
        "continuity": "「っ」で短く切れる形から、一瞬で成立する変化を予測します。",
        "action": "一瞬で成立する変化・刺激を予測します。",
    },
}

def build_phon_table(exclude_word=None, hide_feature=None):
    """Sound-shape reference; keep the current word out of review examples."""
    table = []
    for p in PHON_DEFS:
        table.append({
            "form": p,
            "fig": PHON_FIGS[p["key"]],
            "examples": "・".join(e for e in p["example"].split("・") if e != exclude_word),
            "pred_cont_label": val_label("continuity", p["pred_cont"]) if p["pred_cont"] else "—（語による）",
            "pred_act_label": val_label("action", p["pred_act"]) if p["pred_act"] else "—（語による）",
            "pred_cont_reason": PHON_PREDICTION_REASONS[p["key"]]["continuity"],
            "pred_act_reason": PHON_PREDICTION_REASONS[p["key"]]["action"],
        })
    return table


# =====================================================================
#  フェーズ1：語ごとの連鎖学習
#    意味 → 音の形 → 継続性 → 動作性 → 意志性 を1語で最後までたどる。
#    前の問いの答えが次の問いの前提になる（「ABAB型なので、継続性は？」）。
# =====================================================================
CHAIN = [
    {"k": 1, "key": "meaning",    "icon": "\U0001f4ad", "title": "意味"},
    {"k": 2, "key": "phon",       "icon": "\U0001f524", "title": "音の形"},
    {"k": 3, "key": "continuity", "icon": "\u23f1",     "title": "継続性"},
    {"k": 4, "key": "action",     "icon": "\U0001f3c3", "title": "動作性"},
    {"k": 5, "key": "volition",   "icon": "\u270b",     "title": "意志性"},
]
CHAIN_BY_K = {c["k"]: c for c in CHAIN}

# 素性値 → 図（選択肢にそのまま出す）
FEATURE_FIGS = {
    "continuity": {"＋": "cont_plus.svg", "変化結果の＋": "result_plus.svg", "ー": "cont_minus.svg"},
    "action":     {"高": "act_high.svg", "中": "act_mid.svg", "低": "act_low.svg"},
    "volition":   {"＋": "vol_plus.svg", "ー": "vol_minus.svg"},
}

# 音韻形態 → その「音のかたち」を示す図
PHON_FIGS = {
    "repeat": "phon_repeat.svg",
    "repeat_var": "phon_repeat_var.svg",
    "qri": "phon_qri.svg",
    "nri": "phon_nri.svg",
    "q": "phon_q.svg",
}

# 選択肢に添える短い説明
FEATURE_OPTION_NOTES = {
    "continuity": {
        "＋": "その状態・動きが時間幅をもって続く",
        "変化結果の＋": "変化は一度きり。そのあと結果の状態が残る",
        "ー": "一瞬で成立し、あとに残らない",
    },
    "action": {
        "高": "具体的な動き、または一瞬の強い変化・刺激",
        "中": "動きが激しくない状態や、続く気持ち・感覚",
        "低": "積極的な動きがなく、ゆるやか／力が抜けている",
    },
    "volition": {
        "＋": "「今から〜しよう」と言える",
        "ー": "自分の意志で起こすものではない",
    },
}


def feature_options(fkey):
    """素性の選択肢（図つき）"""
    fdef = next(f for f in FEATURE_DEFS if f["key"] == fkey)
    return [{"value": v,
             "label": val_label(fkey, v),
             "fig": FEATURE_FIGS[fkey][v],
             "note": FEATURE_OPTION_NOTES[fkey][v],
             "phon_label": {"＋": "2モーラ反復形", "変化結果の＋": "「っ＋り」型", "ー": "「っ」でおわる型"}.get(v) if fkey == "continuity" else None}
            for v in fdef["options"]]


def phon_options(word):
    """全5種類の音の形。選択肢には語例を付けない。"""
    return [{"value": p["key"], "label": p["label"], "term": p["term"],
             "fig": PHON_FIGS.get(p["key"])} for p in PHON_DEFS]


def _chip(cap, val, sub=None, fig=None):
    """連鎖の可視化で使う小カード（確定した事実／問う素性）"""
    return {"cap": cap, "val": val, "sub": sub, "fig": fig}


def chain_question(w, k):
    """k番目の問い。前の段で確定したことを図で示し、次に問う素性へつなげる。

    文章での説明はやめ、「確定した事実 →（関係）→ 次に問う素性」を
    小カードと矢印で見せる（テンプレート側の .flow）。
    """
    cat = get_category(w)
    phon = PHON_BY_KEY[w["phon"]]
    step = CHAIN_BY_K[k]

    cont_chip = _chip("継続性", val_label("continuity", cat["continuity"]),
                      fig=FEATURE_FIGS["continuity"][cat["continuity"]])
    act_chip = _chip("動作性", val_label("action", cat["action"]),
                     fig=FEATURE_FIGS["action"][cat["action"]])

    if k == 1:
        return {"step": step, "kind": "meaning",
                "flow": {"known": [_chip("学習する語", f'「{w["word"]}」')],
                         "why": "場面から読みとる",
                         "ask": {"cap": "意味"}},
                "prompt": f'この場面の「{w["word"]}」に最も近い意味はどれ？',
                "meaning_opts": meaning_options(w)}

    if k == 2:
        return {"step": step, "kind": "phon",
                "prompt": f'「{w["word"]}」の音の形は？',
                "phon_opts": phon_options(w)}

    if k == 3:
        return {"step": step, "kind": "feature", "fkey": "continuity",
                "flow": {"known": [_chip("音の形", phon["label"], phon["term"],
                                         fig=PHON_FIGS.get(phon["key"]))],
                         "why": None,
                         "ask": {"cap": "継続性"}},
                "prompt": f'「{w["word"]}」の継続性は？',
                "options": feature_options("continuity")}

    if k == 4:
        return {"step": step, "kind": "feature", "fkey": "action",
                "flow": {"known": [cont_chip],
                         "why": "気持ち・感覚の変化と続き方" if cat["kind"] == "感情・感覚" else "体の動きの強さ・積極性に注目",
                         "ask": {"cap": "動作性"}},
                "prompt": f'「{w["word"]}」の動作性は？',
                "options": feature_options("action")}

    return {"step": step, "kind": "feature", "fkey": "volition",
            "flow": {"known": [_chip("意味", w["meaning"])],
                     "why": "その気持ち・感覚を自分で起こせる？" if cat["kind"] == "感情・感覚" else "自分で始める動き？ 状況への反応？",
                     "ask": {"cap": "意志性"}},
            "prompt": f'「{w["word"]}」の意志性は？',
            "options": feature_options("volition")}


def chain_feedback(w, k, choice):
    """k番目の答え合わせ。正誤と、素性にもとづく理由を返す。"""
    cat = get_category(w)
    phon = PHON_BY_KEY[w["phon"]]

    if k == 1:
        chosen = get_word(choice)
        return {"ok": choice == w["id"],
                "user": chosen["meaning"] if chosen else "(未選択)",
                "correct": w["meaning"],
                "why": f'場面：{w["scene"]}',
                "extra": "意味がはっきりすると、このあとの素性の判断がぶれなくなります。"}

    if k == 2:
        chosen = PHON_BY_KEY.get(choice)
        pred_act = (val_label("action", phon["pred_act"]) if phon["pred_act"]
                    else "予測できない（語による）")
        return {"ok": choice == phon["key"],
                "user": chosen["label"] if chosen else "(未選択)",
                "correct": f'{phon["label"]}（{phon["term"]}）',
                "why": f'この形は「{phon["hint"]}」という特徴があります。',
                "extra": (f'予測される継続性：〈{val_label("continuity", phon["pred_cont"])}〉／'
                          f'予測される動作性：〈{pred_act}〉')}

    fkey = {3: "continuity", 4: "action", 5: "volition"}[k]
    fb = feature_feedback(w, fkey)
    return {"ok": choice == fb["correct_value"],
            "user": val_label(fkey, choice) if choice else "(未選択)",
            "correct": fb["correct_label"],
            "why": fb["why"],
            "extra": fb["general"],
            "fig": FEATURE_FIGS[fkey].get(fb["correct_value"])}


def learner_state(request, word_id):
    return learning_state.read(request.state.participant, request.state.study_group, word_id)


def update_learner(request, word_id, change):
    return learning_state.update(request.state.participant, request.state.study_group, word_id, change)


def active_context_review(state, token):
    """Show remediation only within the return flow issued by an actual error."""
    return bool(token and token == state.get("context_review_token") and state.get("context_review"))


def clear_context_review(state):
    state.update(context_review=[], context_review_token="")


def review_target(value, k):
    """A review can return only to a later question in the same word's chain."""
    try:
        target = int(value)
    except (TypeError, ValueError):
        return None
    return target if k < target <= len(CHAIN) else None


def chain_next_url(word_id, k, review_for=None):
    if k == len(CHAIN):
        return f"/word/{word_id}/f1/done"
    url = f"/word/{word_id}/f1/{k + 1}"
    if k == 3:
        url += "/kind"
    if review_for and k + 1 < review_for:
        url += f"?review_for={review_for}"
    return url


def chain_review_url(word_id, k, review_for=None):
    review_k = max(1, k - 1)
    url = f"/word/{word_id}/f1/{review_k}"
    if k > 1:
        url += f"?review_for={review_for or k}"
    return url


def chain_retry_feedback(w, k, choice):
    """One word-specific sentence; diagrams describe only the learner's selection."""
    word = f'「{w["word"]}」'
    if k == 1:
        chosen = get_word(choice)
        message = (f'「{chosen["meaning"]}」に近いオノマトペは「{chosen["word"]}」です。もう一度選んでみましょう。'
                   if chosen else '意味をもう一度選んでみましょう。')
        return {"message": message, "fig": None}
    if k == 2:
        chosen = PHON_BY_KEY.get(choice)
        message = (f'{chosen["label"]}の並びと{word}の並びは一致しません。'
                   if chosen else f'{word}の音の並びに合う形を選んでみましょう。')
        return {"message": message, "fig": PHON_FIGS.get(choice)}
    if k == 5:
        if get_category(w)["kind"] == "感情・感覚":
            message = f'{word}の意味をもう一度確かめ，感情・感覚を表すオノマトペかどうか考えてみましょう．'
        else:
            message = f'{word}は，自分でその動作・過ごし方を選べるのか，状況に反応して起こるのかを，もう一度考えてみましょう．'
        return {"message": message, "fig": FEATURE_FIGS["volition"].get(choice)}
    fkey = {3: "continuity", 4: "action", 5: "volition"}[k]
    if get_category(w)["kind"] == "感情・感覚":
        message = {
            3: f'{word}の気持ち・感覚の続き方（一瞬・続く・結果が残る）を考え、音の形から継続性を見直しましょう。',
            4: f'{word}の気持ち・感覚が一瞬の変化か、時間幅のある状態かを考え、継続性から動作性を見直しましょう。',
            5: f'{word}の気持ち・感覚を意志で起こせるかを考え、動作性から意志性を見直しましょう。',
        }[k]
    else:
        message = {
            3: f'{word}の動き・様子が続くのか、一瞬で終わるのかを考え、音の形から継続性を見直しましょう。',
            4: f'{word}の体の動きの強さ・積極性を考え、継続性から動作性を見直しましょう。',
            5: f'{word}の動き・様子を自分で始めるのか、状況への反応で起こるのかを考え、動作性から意志性を見直しましょう。',
        }[k]
    return {"message": message, "fig": FEATURE_FIGS[fkey].get(choice)}


@app.get("/word/{word_id}", response_class=HTMLResponse)
async def word_map(request: Request, word_id: str):
    """その語の学習マップ。フェーズ1〜3のどこにいるかを示す。"""
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    if request.state.study_group == "control":
        return templates.TemplateResponse(request, "control_meaning.html", {
            "word": w, "question": chain_question(w, 1), "feedback": None})
    idx = [x["id"] for x in WORDS].index(w["id"])
    return templates.TemplateResponse(request, "word_map.html", {
        "word": w, "chain": CHAIN,
        "course": course_progress(request),
        "n": idx + 1, "total": len(WORDS),
        "next_word": WORDS[idx + 1] if idx + 1 < len(WORDS) else None,
    })


@app.post("/word/{word_id}/meaning/check", response_class=HTMLResponse)
async def control_meaning_check(request: Request, word_id: str):
    w = get_word(word_id)
    if not w or request.state.study_group != "control":
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    feedback = chain_feedback(w, 1, form.get("choice", ""))
    def remember_meaning(s):
        s['meaning_passed'] = feedback['ok']
        if not feedback['ok']:
            s.update(context_passed=False, demo_context_reviewed=False)
    update_learner(request, word_id, remember_meaning)
    return templates.TemplateResponse(request, "control_meaning.html", {
        "word": w, "question": None,
        "feedback": feedback, "hide_learning_navigation": not feedback["ok"],
        "retry_feedback": chain_retry_feedback(w, 1, form.get("choice", ""))})

@app.get("/reference", response_class=HTMLResponse)
async def reference(request: Request):
    return templates.TemplateResponse(request, "phase1_summary.html", {
        "knowledge": KNOWLEDGE,
        "categories": CATEGORIES,
        "phon_table": build_phon_table(),
        "figs": FEATURE_FIGS,
        "expr_cards": expression_cards(),
        "expr_guide": KNOWLEDGE["expr_guide"],
        "expr_note": KNOWLEDGE["expr_note"],
        "include_grammar": False,
        "course": course_progress(request),
    })


@app.post('/reference/complete')
async def feature_knowledge_complete(request: Request):
    form = await request.form()
    if form.get('_study_participant') != request.state.participant:
        return HTMLResponse('利用者が変わりました．画面を読み込み直してください．', status_code=409)
    update_learner(request, '__course__', lambda s: s.update(features_known=True))
    return RedirectResponse('/', status_code=303)


@app.get('/reference/grammar', response_class=HTMLResponse)
async def grammar_reference(request: Request):
    course = course_progress(request)
    return templates.TemplateResponse(request, 'grammar_reference.html', {
        'course': course, 'expr_cards': expression_cards(), 'figs': FEATURE_FIGS,
        'include_grammar': True,
    })


@app.post('/reference/grammar/complete')
async def grammar_knowledge_complete(request: Request):
    form = await request.form()
    if form.get('_study_participant') != request.state.participant:
        return HTMLResponse('利用者が変わりました．画面を読み込み直してください．', status_code=409)
    update_learner(request, '__course__', lambda s: s.update(grammar_known=True))
    return RedirectResponse('/', status_code=303)


@app.get("/word/{word_id}/f1/done", response_class=HTMLResponse)
async def phase1_chain_done(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/phase1")
    if not learning_state.phase1_complete(learner_state(request, word_id)):
        return RedirectResponse(f'/word/{word_id}/f1/1', status_code=303)
    cat = get_category(w)
    idx = [x["id"] for x in WORDS].index(w["id"])
    nxt = WORDS[idx + 1] if idx + 1 < len(WORDS) else None
    return templates.TemplateResponse(request, "phase1_chain_done.html", {
        "word": w, "category": cat, "chain": CHAIN,
        "profile": profile_str(cat),
        "feature_reasons": {f: feature_reason(w, f) for f in ("continuity", "action", "volition")},
        "phon": PHON_BY_KEY[w["phon"]],
        "figs": FEATURE_FIGS,
        "next_word": nxt,
        "course": course_progress(request),
    })



def _q_feat(fkey=None, word=None):
    w = word or random.choice(WORDS)
    f = (next(x for x in FEATURE_DEFS if x["key"] == fkey) if fkey
         else random.choice(FEATURE_DEFS))
    phon = PHON_BY_KEY[w["phon"]]
    return {
        "type": "feat", "spec": f'f:{w["id"]}:{f["key"]}',
        "word": w, "feature": f,
        "prompt": f'「{w["word"]}」の{f["name"]}は？',
        "options": f["options"],
        "hint_feature": f["key"],
        "hint_extra": f'音の形：{phon["label"]}（{phon["term"]}）→ {phon["hint"]}',
    }


def _q_phon(phon=None, fkey=None):
    p = phon or random.choice([x for x in PHON_DEFS if x["pred_cont"] or x["pred_act"]])
    if not fkey:
        fkey = random.choice([f for f in ("continuity", "action") if p[PRED_COL[f]]])
    fdef = next(f for f in FEATURE_DEFS if f["key"] == fkey)
    return {
        "type": "phon", "spec": f'p:{p["key"]}:{fkey}',
        "word": None, "feature": fdef,
        "prompt": f'「{p["label"]}」（{p["term"]}）の語は、{fdef["name"]}がどうなりやすい？',
        "sub": f'この形の語の例：{p["example"]}',
        "options": fdef["options"],
        "hint_feature": fkey,
        "hint_extra": f'この形は「{p["hint"]}」という特徴があります。',
    }


def _q_same(fkey=None):
    fkey = fkey or random.choice(["continuity", "action", "volition"])
    fdef = next(f for f in FEATURE_DEFS if f["key"] == fkey)
    for _ in range(30):
        target = random.choice(WORDS)
        tv = CAT_BY_ID[target["category_id"]][fkey]
        same = [w for w in WORDS if w["id"] != target["id"]
                and CAT_BY_ID[w["category_id"]][fkey] == tv]
        diff = [w for w in WORDS if CAT_BY_ID[w["category_id"]][fkey] != tv]
        if same and len(diff) >= 3:
            opts = fixed_options([same[0]] + diff[:3], WORDS.index(target))
            return {
                "type": "same", "spec": f'S:{target["id"]}:{fkey}',
                "word": target, "feature": fdef,
                "prompt": f'「{target["word"]}」と同じ{fdef["name"]}を持つオノマトペはどれ？',
                "sub": f'まず「{target["word"]}」の{fdef["name"]}を考え、次に選択肢の語と比べましょう。',
                "word_options": opts,
                "hint_feature": fkey,
                "hint_extra": f'「{target["word"]}」の場面：{target["scene"]}',
            }
    return _q_feat()


def _q_cat():
    for _ in range(30):
        cat = random.choice(CATEGORIES)
        inside = [w for w in WORDS if w["category_id"] == cat["id"]]
        outside = [w for w in WORDS if w["category_id"] != cat["id"]]
        if inside and len(outside) >= 3:
            opts = fixed_options([inside[0]] + outside[:3], CATEGORIES.index(cat))
            return {
                "type": "cat", "spec": f'C:{cat["id"]}',
                "word": None, "feature": None, "category": cat,
                "prompt": f'〈{profile_str(cat)}〉を持つ{cat["kind"]}のオノマトペはどれ？',
                "sub": "選択肢の語の素性を1つずつ確かめて、3つの素性がすべて合うものを選びましょう。",
                "word_options": opts,
                "hint_feature": None,
                "hint_extra": f'このカテゴリーは「{cat["name"]}」です。',
            }
    return _q_feat()


# 総合ドリルの出題構成（タイプ, 問数）
DRILL_PLAN = [("feat", 4), ("phon", 1), ("same", 1)]



@app.get("/word/{word_id}/f1/2/kind", response_class=HTMLResponse, include_in_schema=False)
@app.get("/word/{word_id}/f1/4/kind", response_class=HTMLResponse)
async def phase1_kind(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "phase1_kind.html", {
        "word": w, "feedback": None, "attempt_id": str(uuid.uuid4()),
        "review_for": review_target(request.query_params.get("review_for"), 4),
    })


@app.post("/word/{word_id}/f1/2/kind/check", response_class=HTMLResponse, include_in_schema=False)
@app.post("/word/{word_id}/f1/4/kind/check", response_class=HTMLResponse)
async def phase1_kind_check(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/", status_code=303)
    form = await request.form()
    choice = form.get("choice", "")
    ok = choice == get_category(w)["kind"]
    demo_can_continue = is_demo_word(w) and choice in ('感情・感覚', '動作')
    learning_state.feature_attempt(request.state.participant, request.state.study_group,
        word_id, "kind", ok, str(form.get("attempt_id") or uuid.uuid4())[:80] + ":" + str(choice)[:80])
    confirm_feature(request, word_id, 'kind', ok or demo_can_continue)
    return templates.TemplateResponse(request, "phase1_kind.html", {
        "word": w, "feedback": {"ok": ok, "user": choice if choice in ("感情・感覚", "動作") else "未選択"},
        "review_for": review_target(form.get("review_for"), 4),
        "demo_can_continue": demo_can_continue,
    })


@app.get("/word/{word_id}/f1/{k}", response_class=HTMLResponse)
async def phase1_chain(request: Request, word_id: str, k: int):
    w = get_word(word_id)
    if not w or k not in CHAIN_BY_K:
        return RedirectResponse("/phase1")
    return templates.TemplateResponse(request, "phase1_chain.html", {
        "word": w, "chain": CHAIN, "k": k,
        "q": chain_question(w, k),
        "attempt_id": str(uuid.uuid4()),
        "review_for": review_target(request.query_params.get("review_for"), k),
        "failures": learner_state(request, word_id).get("feature_failures", {}).get(str(k), 0),
    })


@app.post("/word/{word_id}/f1/{k}/check", response_class=HTMLResponse)
async def phase1_chain_check(request: Request, word_id: str, k: int):
    w = get_word(word_id)
    if not w or k not in CHAIN_BY_K:
        return RedirectResponse("/phase1")
    form = await request.form()
    choice = form.get("choice", "")
    fb = chain_feedback(w, k, choice)
    outcome = learning_state.feature_attempt(request.state.participant, request.state.study_group,
        word_id, k, fb["ok"], str(form.get("attempt_id") or uuid.uuid4())[:80] + ":" + str(choice)[:80])
    # A browser refresh of the same POST is not another failed attempt.
    fb["ok"] = outcome["ok"]
    demo_can_continue = is_demo_word(w) and valid_feature_choice(w, k, choice)
    confirm_feature(request, word_id, k, fb['ok'] or demo_can_continue)
    review_for = review_target(form.get("review_for"), k)
    retry_url = f"/word/{word_id}/f1/{k}" + (f"?review_for={review_for}" if review_for else "")
    review_k = max(1, k - 1)
    review_url = chain_review_url(word_id, k, review_for)
    emotion_action = k == 4 and get_category(w)["kind"] == "感情・感覚"
    action_example = k == 4 and not emotion_action and not fb["ok"]
    hide_phon_feature = None if emotion_action else "action" if k == 3 else "both"
    phon_table = build_phon_table(w["word"], hide_phon_feature) if not fb["ok"] and (k in (2, 3) or emotion_action) else []
    retry_feedback = chain_retry_feedback(w, k, choice)
    return templates.TemplateResponse(request, "phase1_chain_result.html", {
        "word": w, "chain": CHAIN, "k": k,
        "step": CHAIN_BY_K[k],
        "fb": fb if fb["ok"] else {"ok": False, "user": fb["user"]},
        "retry_feedback": retry_feedback,
        "feedback_feature_options": feature_options({3: "continuity", 4: "action", 5: "volition"}[k]) if k >= 3 and not fb["ok"] else [],
        "feedback_phon_table": phon_table,
        "hide_phon_feature": hide_phon_feature,
        "feedback_action_example": action_example, "figs": FEATURE_FIGS,
        "failures": outcome["failures"], "review_for": review_for,
        "retry_url": retry_url, "review_url": review_url,
        "review_title": CHAIN_BY_K[review_k]["title"] if k > 1 else "場面",
        "next_url": chain_next_url(word_id, k, review_for),
        "next_k": k + 1 if k < len(CHAIN) else None,
        "demo_can_continue": demo_can_continue,
    })


@app.post("/word/{word_id}/f1/{k}/continue")
async def phase1_chain_continue(request: Request, word_id: str, k: int):
    if not get_word(word_id) or k not in CHAIN_BY_K:
        return RedirectResponse("/", status_code=303)
    # Legacy forms must never reveal an answer or skip an unconfirmed question.
    return RedirectResponse(f"/word/{word_id}/f1/{k}", status_code=303)



@app.get("/drill/features", response_class=HTMLResponse)
async def phase1_drill(request: Request):
    builders = {"feat": _q_feat, "phon": _q_phon, "same": _q_same, "cat": _q_cat}
    questions = []
    for kind, n in DRILL_PLAN:
        for _ in range(n):
            questions.append(builders[kind]())
    random.shuffle(questions)
    for i, q in enumerate(questions):
        q["idx"] = i
    return templates.TemplateResponse(request, "phase1_drill.html", {
        "questions": questions, "n": len(questions),
        "knowledge": KNOWLEDGE,
    })


def grade_feature_questions(form):
    """素性系の問題（feat / phon / same / cat）を採点し、素性ベースの解説をつける。
    段階演習（/phase1/stage/n）と総合ドリル（/phase1/drill）で共用する。"""
    results = []
    n_correct = 0
    i = 0
    while f"spec_{i}" in form:
        spec = form.get(f"spec_{i}", "")
        choice = form.get(f"choice_{i}", "")
        r = None

        if spec.startswith("f:"):
            _, word_id, fkey = spec.split(":", 2)
            w = get_word(word_id)
            if w:
                fb = feature_feedback(w, fkey)
                ok = (choice == fb["correct_value"])
                r = {"type": "feat", "word": w,
                     "title": f'「{w["word"]}」の{FEATURE_NAME[fkey]}',
                     "user": choice, "correct_value": fb["correct_value"],
                     "ok": ok,
                     "explain": fb["why"],
                     "extra": fb["general"]}

        elif spec.startswith("p:"):
            _, pkey, fkey = spec.split(":", 2)
            p = PHON_BY_KEY.get(pkey)
            if p:
                correct = p[PRED_COL[fkey]]
                ok = (choice == correct)
                extra = p["pred_note"]
                r = {"type": "phon", "word": None,
                     "title": f'「{p["label"]}」の{FEATURE_NAME[fkey]}の予測',
                     "user": choice, "correct_value": correct, "ok": ok,
                     "explain": f'{p["label"]}は〈{val_label(fkey, correct)}〉になりやすい形です。',
                     "extra": extra}

        elif spec.startswith("S:"):
            _, word_id, fkey = spec.split(":", 2)
            target = get_word(word_id)
            chosen = get_word(choice)
            if target:
                tv = CAT_BY_ID[target["category_id"]][fkey]
                cv = CAT_BY_ID[chosen["category_id"]][fkey] if chosen else None
                ok = (cv == tv)
                r = {"type": "same", "word": target,
                     "title": f'「{target["word"]}」と同じ{FEATURE_NAME[fkey]}の語',
                     "user": f'{chosen["word"]}（{val_label(fkey, cv)}）' if chosen else "(未選択)",
                     "correct_value": f'{val_label(fkey, tv)}の語',
                     "ok": ok,
                     "explain": feature_reason(target, fkey),
                     "extra": (f'選んだ「{chosen["word"]}」は〈{val_label(fkey, cv)}〉なので違います。'
                               if chosen and not ok else FEATURE_EXPLAINS[fkey])}

        elif spec.startswith("C:"):
            cat_id = spec[2:]
            cat = CAT_BY_ID.get(cat_id)
            chosen = get_word(choice)
            if cat:
                ok = (chosen is not None and chosen["category_id"] == cat_id)
                answer = next(w["word"] for w in WORDS if w["category_id"] == cat_id)
                r = {"type": "cat", "word": None,
                     "title": f'〈{profile_str(cat)}〉の{cat["kind"]}のオノマトペ',
                     "user": chosen["word"] if chosen else "(未選択)",
                     "correct_value": f'{cat["name"]}の語（例：{answer}）',
                     "ok": ok,
                     "explain": f'この素性の組み合わせは「{cat["name"]}」です。{cat["profile_text"]}',
                     "extra": (f'選んだ「{chosen["word"]}」は「{CAT_BY_ID[chosen["category_id"]]["name"]}」'
                               f'＝〈{profile_str(CAT_BY_ID[chosen["category_id"]])}〉です。'
                               if chosen and not ok else "")}

        if r:
            r["no"] = len(results) + 1
            results.append(r)
            n_correct += 1 if r["ok"] else 0
        i += 1
    return results, n_correct


@app.post("/drill/features/check", response_class=HTMLResponse)
async def phase1_drill_check(request: Request):
    form = await request.form()
    results, n_correct = grade_feature_questions(form)
    return templates.TemplateResponse(request, "phase1_drill_result.html", {
        "results": results, "n_correct": n_correct, "total": len(results),
    })


# =====================================================================
#  学習前の知識：文法形式と前接条件
# =====================================================================
def expression_cards():
    expr_cards = []
    for e in EXPRESSIONS:
        reqs = []
        conditions = {}
        for fkey in ("continuity", "action", "volition"):
            allowed = [v for v in e[REQ_COL[fkey]].split("|") if v]
            conditions[fkey] = "・".join("変化結果＋" if v == "変化結果の＋" else v for v in allowed) if allowed else "制限なし"
            if allowed:
                reqs.append({"key": fkey, "name": FEATURE_NAME[fkey],
                             "text": req_label(fkey, allowed),
                             "why": e[WHY_COL[fkey]]})
        expr_cards.append({"expr": e, "reqs": reqs, "conditions": conditions})

    return expr_cards


@app.get("/word/{word_id}/f2/learn")
async def f2_learn(word_id: str):
    """Keep old bookmarks pointing at the relocated introductory knowledge."""
    if not get_word(word_id):
        return RedirectResponse("/")
    return RedirectResponse("/reference/grammar", status_code=303)


# ---------------------------------------------------------------------
#  前接条件ドリル
#    E cond … 表現形式の前接条件を答える
#    F pair … その表現形式と結びつく語を選ぶ
# ---------------------------------------------------------------------
EXPR_DRILL_PLAN = [("cond", 2), ("pair", 2)]


def _q_cond():
    e = random.choice(EXPRESSIONS)
    pool = list(dict.fromkeys(x["cond_text"] for x in EXPRESSIONS if x["cond_text"] != e["cond_text"]))
    opts = fixed_options([e["cond_text"]] + pool[:3], EXPRESSIONS.index(e))
    return {
        "type": "cond", "spec": f'x:{e["key"]}',
        "prompt": f'「〜{e["label"]}」はどんな素性のオノマトペと結びつく？',
        "sub": f'局面：{e["phase"]}／使い方の例：「{e["example"]}」',
        "options": opts,
        "hint": f'この形式が表す局面（{e["phase"]}）から考えましょう。'
                f'{e["ok_example"]} ／ {e["ng_example"]}',
    }


def _q_pair():
    for _ in range(30):
        e = random.choice(EXPRESSIONS)
        ok_words = [w for w in WORDS if expr_combines(CAT_BY_ID[w["category_id"]], e)]
        ng_words = [w for w in WORDS if not expr_combines(CAT_BY_ID[w["category_id"]], e)]
        if ok_words and len(ng_words) >= 3:
            opts = fixed_options([ok_words[0]] + ng_words[:3], EXPRESSIONS.index(e))
            return {
                "type": "pair", "spec": f'y:{e["key"]}',
                "prompt": f'「〜{e["label"]}」と結びつくオノマトペはどれ？',
                "sub": f'前接条件：{e["cond_text"]}',
                "word_options": opts,
                "hint": f'各語の素性を思い出して、条件〈{e["cond_text"]}〉を満たすか照合しましょう。',
            }
    return _q_cond()


@app.get("/drill/expressions", response_class=HTMLResponse)
async def phase2_drill(request: Request):
    builders = {"cond": _q_cond, "pair": _q_pair}
    questions = []
    for kind, n in EXPR_DRILL_PLAN:
        for _ in range(n):
            questions.append(builders[kind]())
    random.shuffle(questions)
    for i, q in enumerate(questions):
        q["idx"] = i
    return templates.TemplateResponse(request, "phase2_drill.html", {
        "questions": questions, "n": len(questions),
    })


@app.post("/drill/expressions/check", response_class=HTMLResponse)
async def phase2_drill_check(request: Request):
    form = await request.form()
    results = []
    n_correct = 0
    i = 0
    while f"spec_{i}" in form:
        spec = form.get(f"spec_{i}", "")
        choice = form.get(f"choice_{i}", "")
        r = None

        if spec.startswith("x:"):
            e = EXPR_BY_KEY.get(spec[2:])
            if e:
                ok = (choice == e["cond_text"])
                r = {"type": "cond",
                     "title": f'「〜{e["label"]}」の前接条件',
                     "user": choice, "correct_value": e["cond_text"], "ok": ok,
                     "explain": f'「〜{e["label"]}」は{e["phase"]}を表し、「{e["example"]}」のように使います。',
                     "lines": [f'{FEATURE_NAME[f]}：{e[WHY_COL[f]]}'
                               for f in ("continuity", "action", "volition") if e[WHY_COL[f]]],
                     "examples": f'{e["ok_example"]} ／ {e["ng_example"]}'}

        elif spec.startswith("y:"):
            e = EXPR_BY_KEY.get(spec[2:])
            chosen = get_word(choice)
            if e:
                ok = bool(chosen) and expr_combines(CAT_BY_ID[chosen["category_id"]], e)
                fb = (expr_feedback(chosen, CAT_BY_ID[chosen["category_id"]], e)
                      if chosen else None)
                r = {"type": "pair",
                     "title": f'「〜{e["label"]}」と結びつく語',
                     "user": chosen["word"] if chosen else "(未選択)",
                     "correct_value": f'前接条件〈{e["cond_text"]}〉を満たす語', "ok": ok,
                     "explain": fb["headline"] if fb else "",
                     "lines": fb["lines"] if fb else [],
                     "examples": f'{e["ok_example"]} ／ {e["ng_example"]}'}

        if r:
            r["no"] = len(results) + 1
            results.append(r)
            n_correct += 1 if r["ok"] else 0
        i += 1

    return templates.TemplateResponse(request, "phase2_drill_result.html", {
        "results": results, "n_correct": n_correct, "total": len(results),
    })


# =====================================================================
#  フェーズ3：例文への適用
# =====================================================================
# =====================================================================
#  Step3：文法形式との線結び（局面別グループ＋段階ヒント）
# =====================================================================
@app.get("/word/{word_id}/f2", response_class=HTMLResponse)
async def f2_match(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    cat = get_category(w)

    # 知識ページと同じ教材順で固定する．
    groups = [{"name": g["name"], "exprs": g["exprs"][:]} for g in EXPR_GROUPS]

    state = learner_state(request, word_id)
    review_token = request.query_params.get("review", "")
    reviewing = active_context_review(state, review_token)
    if not reviewing and state.get("context_review"):
        state = update_learner(request, word_id, clear_context_review)
    retry_token = request.query_params.get("retry", "")
    retrying = bool(retry_token and retry_token == state.get("matching_retry_token"))
    preserve_conditions = retrying or reviewing
    if not retrying and (state.get("connections") or state.get("matching_retry_token")):
        def reset_lines(s):
            s.update(connections=[], matching_retry_token="", matching_feedback={})
            if not reviewing:
                s['matching_conditions'] = {}
        state = update_learner(request, word_id, reset_lines)
    if not preserve_conditions or not state.get('matching_session'):
        state = update_learner(request, word_id, lambda s: s.update(
            matching_session=str(uuid.uuid4()), matching_condition_checks={}))
    saved_conditions = state.get('matching_conditions', {}) if preserve_conditions else {}
    checked_expressions = [e['key'] for e in EXPRESSIONS
                           if state.get('matching_condition_checks', {}).get(e['key']) ==
                           checked_condition_values(saved_conditions, e['key'])] if saved_conditions else []
    return templates.TemplateResponse(request, "step3.html", {
        "word": w,
        "word_hint": profile_str(cat),
        "expr_groups": groups,
        "expressions": EXPRESSIONS,
        "saved_connections": state.get("connections", []) if retrying else [],
        "saved_conditions": saved_conditions,
        "checked_expressions": checked_expressions,
        "matching_session": state['matching_session'],
        "expression_numbers": {e['key']: i + 1 for i, e in enumerate(EXPRESSIONS)},
        "demo_autofill_used": is_demo_word(w) and preserve_conditions and state.get("demo_autofill_used", False),
        "condition_options": CONDITION_OPTIONS, "feature_names": FEATURE_NAME,
        "expr_cards": expression_cards(),
        # Only the demonstration word receives bulk-input and matching answers.
        "demo_matching_answers": {
            "connections": [e["key"] for e in EXPRESSIONS if expr_combines(cat, e)],
            "conditions": [f"condition_{e['key']}_{feature}_{code}"
                           for e in EXPRESSIONS for feature, options in CONDITION_OPTIONS.items()
                           for code, value in options
                           if value in (e[CONDITION_FIELDS[feature]].split("|")
                                        if e[CONDITION_FIELDS[feature]] else ["制限なし"])],
        } if is_demo_word(w) else None,
        "context_review": state.get("context_review", []) if reviewing else [],
        "review_token": review_token if reviewing else "",
    })


@app.post("/word/{word_id}/f2/conditions/{expression_key}/check")
async def condition_check(request: Request, word_id: str, expression_key: str):
    from fastapi.responses import JSONResponse
    if not get_word(word_id) or expression_key not in EXPR_BY_KEY:
        return JSONResponse({"error": "unknown exercise"}, status_code=404)
    form = await request.form()
    answers, results = grade_conditions(form, expression_key)
    accepted = {}

    def remember(s):
        if not s.get('matching_session') or form.get('_study_matching_session') != s['matching_session']:
            return
        accepted['ok'] = True
        checks = s.setdefault('matching_condition_checks', {})
        if all(r['ok'] for r in results):
            checks[expression_key] = checked_condition_values(answers, expression_key)
        else:
            checks.pop(expression_key, None)

    update_learner(request, word_id, remember)
    if not accepted:
        return JSONResponse({'error': 'matching_session_changed', 'message': '学習画面が更新されています．画面を読み込み直してください．'}, status_code=409)
    return JSONResponse({
        "all_correct": all(r["ok"] for r in results),
        "correct_by_feature": {r["feature_key"]: r["ok"] for r in results},
    })


@app.post('/word/{word_id}/f2/autofill/check')
async def demo_autofill_check(request: Request, word_id: str):
    """The A demonstration button confirms its supplied answers in one request."""
    from fastapi.responses import JSONResponse
    w = get_word(word_id)
    if request.state.study_group != 'experiment' or not w or not is_demo_word(w):
        return JSONResponse({'error': 'unknown exercise'}, status_code=404)
    form = await request.form()
    answers, results = grade_conditions(form)
    cat = get_category(w)
    if (form.get('demo_autofill_used') != '1' or not all(r['ok'] for r in results)
            or any((form.get(e['key']) == '○') != expr_combines(cat, e) for e in EXPRESSIONS)):
        return JSONResponse({'error': 'invalid_autofill', 'message': '一括入力できませんでした．もう一度お試しください．'}, status_code=422)
    accepted = {}

    def confirm(s):
        if not s.get('matching_session') or form.get('_study_matching_session') != s['matching_session']:
            return
        s['matching_condition_checks'] = {e['key']: checked_condition_values(answers, e['key']) for e in EXPRESSIONS}
        accepted['ok'] = True

    update_learner(request, word_id, confirm)
    if not accepted:
        return JSONResponse({'error': 'matching_session_changed', 'message': '学習画面が更新されています．画面を読み込み直してください．'}, status_code=409)
    return await f2_check(request, word_id)


@app.post("/word/{word_id}/f2/check", response_class=HTMLResponse)
async def f2_check(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    cat = get_category(w)
    form = await request.form()

    state = learner_state(request, word_id)
    pending = pending_matching_conditions(state, form)
    if pending:
        request.state.answer_receipt = ''
        message = f'前接条件の判定がまだ終わっていません．全{len(EXPRESSIONS)}形式の前接条件を判定し，すべて正解にしてください．'
        if 'application/json' in request.headers.get('accept', ''):
            from fastapi.responses import JSONResponse
            return JSONResponse({'error': 'conditions_incomplete', 'message': message,
                                 'remaining': len(pending)}, status_code=422)
        return templates.TemplateResponse(request, 'matching_conditions_required.html',
                                          {'word': w, 'message': message}, status_code=422)

    expr_results = []
    n_expr_correct = 0
    for e in EXPRESSIONS:
        fb = expr_feedback(w, cat, e)
        can_combine = fb["ok"]
        user_connected = (form.get(e["key"]) == "○")
        ok = (can_combine == user_connected)
        n_expr_correct += 1 if ok else 0
        expr_results.append({
            "key": e["key"],
            "label": e["label"], "phase": e["phase"], "cond_text": e["cond_text"],
            "checks": fb["checks"],
            "comparison": [{"key": fkey, "name": FEATURE_NAME[fkey],
                "actual": val_label(fkey, cat[fkey]),
                "req": next((c["req"] for c in fb["checks"] if c["key"] == fkey), "制限なし"),
            } for fkey in ("continuity", "action", "volition")],
            "should": can_combine, "connected": user_connected, "ok": ok,
            "headline": fb["headline"], "lines": fb["lines"],
            "no_cond": fb["no_cond"],
            "example": e["ok_example"] if can_combine else e["ng_example"],
        })

    conditions, condition_results = grade_conditions(form)
    all_correct = (n_expr_correct == len(EXPRESSIONS) and all(r["ok"] for r in condition_results))
    retry_token = str(uuid.uuid4()) if not all_correct else ""
    state = learner_state(request, word_id)
    review_token = str(form.get("review_token", ""))
    reviewing = active_context_review(state, review_token)
    if not reviewing and state.get("context_review"):
        state = update_learner(request, word_id, clear_context_review)
    review_query = f"?review={review_token}" if reviewing else ""
    retry_params = {"review": review_token} if reviewing else {}
    if retry_token:
        retry_params["retry"] = retry_token
    retry_query = "?" + urlencode(retry_params) if retry_params else ""
    feedback_context = {
        "request": request,
        "word": w, "category": cat,
        "profile": profile_str(cat),
        "expr_results": expr_results,
        "n_expr_correct": n_expr_correct, "total_expr": len(EXPRESSIONS),
        "expr_explain": cat["expr_explain"],
        "all_correct": all_correct,
        "demo_can_continue": is_demo_word(w),
        "condition_errors": [r for r in condition_results if not r["ok"]],
        "selected_results": [r for r in expr_results if r["connected"]],
        "has_missing": any(r["should"] and not r["connected"] for r in expr_results),
        "context_review": state.get("context_review", []) if reviewing else [],
        "retry_url": f"/word/{word_id}/f2{retry_query}",
        "context_url": f"/word/{word_id}/f3{review_query}",
    }
    update_learner(request, word_id, lambda s: s.update(
        connections=[r["key"] for r in expr_results if r["connected"]] if not all_correct else [],
        matching_conditions=conditions,
        demo_autofill_used=is_demo_word(w) and form.get("demo_autofill_used") == "1",
        matching_retry_token=retry_token,
        matching_feedback={k: v for k, v in feedback_context.items() if k != "request"} if not all_correct else {}))
    if "application/json" in request.headers.get("accept", ""):
        from fastapi.responses import JSONResponse
        return JSONResponse({
            "all_correct": all_correct, "has_missing": feedback_context["has_missing"],
            "context_url": request.scope.get("study_prefix", "") + feedback_context["context_url"] if all_correct or is_demo_word(w) else None,
            "has_condition_errors": bool(feedback_context["condition_errors"]),
            "feedback_url": request.scope.get("study_prefix", "") + f"/word/{word_id}/f2/feedback?attempt={retry_token}" if not all_correct else None,
        })
    return templates.TemplateResponse(request, "step3_result.html", feedback_context)


@app.get("/word/{word_id}/f2/feedback", response_class=HTMLResponse)
async def f2_feedback(request: Request, word_id: str):
    if not get_word(word_id):
        return RedirectResponse("/", status_code=303)
    state = learner_state(request, word_id)
    token = request.query_params.get("attempt", "")
    if not token or token != state.get("matching_retry_token") or not state.get("matching_feedback"):
        return RedirectResponse(f"/word/{word_id}/f2", status_code=303)
    return templates.TemplateResponse(request, "step3_result.html", state["matching_feedback"])


# =====================================================================
#  Step4：例文の練習（語ごとの自然文＋誤答は素性条件を満たさない形から自動生成）
# =====================================================================
FORM_COL = {"base": "form_base", "past": "form_past"}


def step4_build(w, n_distractors=2, saved_options=None):
    cat = get_category(w)
    ok_keys = CAT_EXPRS.get(cat["id"], set())
    ng_exprs = [e for e in EXPRESSIONS if e["key"] not in ok_keys]

    questions = []
    for q in PRACTICE.get(w["id"], []):
        col = FORM_COL.get(q["form"], "form_base")
        correct = EXPR_BY_KEY[q["correct_key"]]
        ds = fixed_options(ng_exprs, q["ord"])[:n_distractors]
        selected_keys = {correct["key"], *(d["key"] for d in ds)}
        saved = (saved_options or {}).get(str(q["ord"]), [])
        if (len(saved) == len(set(saved)) == len(selected_keys) and q["correct_key"] in saved
                and all(k in EXPR_BY_KEY and (k == q["correct_key"] or k not in ok_keys) for k in saved)):
            # Keep choices from an in-progress review, including before this revision,
            # while replacing their old random ordering with the fixed order.
            selected_keys = set(saved)
        ordered = [correct] + [e for e in EXPRESSIONS if e["key"] in selected_keys and e["key"] != correct["key"]]
        position = WORDS.index(w) * len(PRACTICE[w["id"]]) + q["ord"]
        opts = [{"key": e["key"], "label": e[col], "phase": e["phase"]}
                for e in fixed_options(ordered, position)]
        questions.append({
            "idx": q["ord"], "text": q["frame"], "options": opts,
            "correct_key": correct["key"],
            "opt_keys": ",".join(o["key"] for o in opts),
            "form": q["form"],
        })
    return questions


@app.get("/word/{word_id}/f3", response_class=HTMLResponse)
async def f3(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    if request.state.study_group == "control":
        return templates.TemplateResponse(request, "control_context.html", {
            "word": w, "questions": step4_build(w),
        })
    cat = get_category(w)
    state = learner_state(request, word_id)
    returning = active_context_review(state, request.query_params.get("review", ""))
    questions = step4_build(w, saved_options=state.get("context_options") if returning else None)

    def prepare(s):
        s["context_options"] = {str(q["idx"]): [o["key"] for o in q["options"]] for q in questions}
        if not returning:
            clear_context_review(s)
            s["context_choices"] = {}

    state = update_learner(request, word_id, prepare)
    return templates.TemplateResponse(request, "step4.html", {
        "word": w, "questions": questions,
        "word_hint": profile_str(cat),
        "saved_choices": state.get("context_choices", {}),
        "returning": returning,
        "matching_url": f"/word/{word_id}/f2" + (f"?review={state['context_review_token']}" if returning else ""),
    })


@app.post("/word/{word_id}/f3/check", response_class=HTMLResponse)
async def f3_check(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    if request.state.study_group == "control":
        form = await request.form()
        results = []
        for q in PRACTICE.get(w["id"], []):
            col = FORM_COL.get(q["form"], "form_base")
            correct = EXPR_BY_KEY[q["correct_key"]]
            choice = form.get(f'choice_{q["ord"]}', "")
            selected = EXPR_BY_KEY.get(choice)
            results.append({
                "no": q["ord"] + 1,
                "ok": choice == q["correct_key"],
                "user_label": selected[col] if selected else "（未選択）",
                "correct_label": correct[col],
                "completed": q["frame"].replace("[ ？ ]", "〈" + correct[col] + "〉"),
            })
        passed = bool(results) and all(r["ok"] for r in results)
        update_learner(request, word_id, lambda s: s.update(context_passed=passed, demo_context_reviewed=False))
        return templates.TemplateResponse(request, "control_context_result.html", {
            "word": w, "results": results,
            "n_correct": sum(r["ok"] for r in results), "total": len(results),
            "hide_learning_navigation": not passed,
        })
    cat = get_category(w)
    form = await request.form()

    results = []
    review = []
    saved_choices = {}
    for q in PRACTICE.get(w["id"], []):
        i = q["ord"]
        col = FORM_COL.get(q["form"], "form_base")
        choice = form.get(f"choice_{i}", "")
        correct = EXPR_BY_KEY[q["correct_key"]]
        ok = (choice == correct["key"])
        selected = EXPR_BY_KEY.get(choice)
        saved_choices[str(i)] = choice if selected else ""
        if not ok:
            mismatches = [c["name"] for c in expr_checks(cat, selected) if not c["ok"]] if selected else []
            review.append({"no": i + 1, "frame": q["frame"],
                           "choice": selected[col] if selected else "未選択",
                           "reason": ("前接条件と合わない素性：" + "・".join(mismatches)) if mismatches
                                     else "語の素性・前接条件と、文中の時間表現を見直しましょう。"})
        results.append({
            "no": i + 1, "ok": ok,
            "completed": q["frame"].replace("[ ？ ]", "〈" + correct[col] + "〉"),
            "label": correct[col], "phase": correct["phase"],
            "user_label": selected[col] if selected else '未選択',
        })
    review_token = str(uuid.uuid4()) if review else ""
    demo_can_continue = is_demo_word(w) and all(form.get(f'choice_{q["ord"]}') in EXPR_BY_KEY for q in PRACTICE[w['id']])
    update_learner(request, word_id, lambda s: s.update(
        context_review=review, context_review_token=review_token, context_choices=saved_choices,
        connections=[], matching_retry_token="", context_passed=not review, demo_context_reviewed=demo_can_continue))
    if review and not demo_can_continue:
        # No completed sentence or correct option is rendered on an error.
        return RedirectResponse(f"/word/{word_id}/f2?review={review_token}", status_code=303)
    return templates.TemplateResponse(request, "step4_result.html", {
        "word": w, "category": cat, "profile": profile_str(cat),
        "all_correct": not review,
        "matching_review_url": f"/word/{word_id}/f2?review={review_token}" if review else "",
        "n_correct": sum(r['ok'] for r in results), "total": len(results),
        "results": results,
    })


# =====================================================================
#  この語の学習完了
# =====================================================================
@app.get("/word/{word_id}/complete", response_class=HTMLResponse)
async def word_complete(request: Request, word_id: str):
    w = get_word(word_id)
    if not w:
        return RedirectResponse("/")
    state = learner_state(request, word_id)
    if not state.get("context_passed") and not (request.state.study_group == 'experiment' and is_demo_word(w) and state.get('demo_context_reviewed')):
        return RedirectResponse(f"/word/{word_id}/f3", status_code=303)
    update_learner(request, word_id, lambda s: s.update(completed=True, completed_via_demo=not state.get('context_passed')))
    if not state.get('context_passed'):
        return templates.TemplateResponse(request, 'demo_complete.html', {'word': w})
    if request.state.study_group == "control":
        idx = [x["id"] for x in WORDS].index(w["id"])
        return templates.TemplateResponse(request, "control_complete.html", {
            "word": w,
            "next_word": WORDS[idx + 1] if idx + 1 < len(WORDS) else None,
        })
    cat = get_category(w)
    ok_keys = CAT_EXPRS.get(cat["id"], set())
    idx = [x["id"] for x in WORDS].index(w["id"])
    return templates.TemplateResponse(request, "complete.html", {
        "word": w, "category": cat, "profile": profile_str(cat), "chain": CHAIN,
        "phon": PHON_BY_KEY[w["phon"]],
        "figs": FEATURE_FIGS,
        "ok_exprs": [e for e in EXPRESSIONS if e["key"] in ok_keys],
        "ng_exprs": [e for e in EXPRESSIONS if e["key"] not in ok_keys],
        "n": idx + 1, "total": len(WORDS),
        "next_word": WORDS[idx + 1] if idx + 1 < len(WORDS) else None,
    })


# =====================================================================
#  旧URLからのリダイレクト（ブックマークを壊さない）
# =====================================================================
@app.get("/phase1")
@app.get("/phase2")
@app.get("/phase3")
async def redirect_phases():
    return RedirectResponse("/")


@app.get("/phase1/summary")
async def redirect_summary():
    return RedirectResponse("/reference")


@app.get("/phase1/drill")
async def redirect_drill1():
    return RedirectResponse("/drill/features")


@app.get("/phase2/drill")
async def redirect_drill2():
    return RedirectResponse("/drill/expressions")


@app.get("/phase1/word/{word_id}/{k}")
async def redirect_chain(word_id: str, k: str):
    return RedirectResponse(f"/word/{word_id}/f1/{k}")


@app.get("/step3/{word_id}")
async def redirect_step3(word_id: str):
    return RedirectResponse(f"/word/{word_id}/f2")


@app.get("/step4/{word_id}")
async def redirect_step4(word_id: str):
    return RedirectResponse(f"/word/{word_id}/f3")
