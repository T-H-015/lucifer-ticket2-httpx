import time
from datetime import datetime
from urllib.parse import urljoin

import questionary
from lxml import html

from httpx_client import HttpxClient, is_follow_host
from precise_clock import JST, PreciseClock, parse_fire_at, wait_until
from config.artist import ARTIST_NAME, GROUP_NAME
from config.auth import NAME
from config.page import DOMAIN, RECAPTCHA_SITE_KEY
from config.ticket import (
    APPLICATION_TICKET_SELECT_INDEX,
    APPLY_TICKET_CSS_SELECTOR,
    CONFIRMATION_BUTTON_ID,
    FIRE_AT,
    FIRE_EARLY_MS,
    HTTPX_LEAD_SEC,
    MANUAL_PAGE_TRANSITION,
    PAY_TYPE,
    RETRY_INTERVAL_MS,
    RETRY_TIMEOUT_SEC,
    STORE_ID,
    VOLUME,
)

_RECAPTCHA_JS = """
const done = arguments[arguments.length - 1];
const key = arguments[0];
const action = arguments[1];
function run() {
  grecaptcha.ready(function() {
    grecaptcha.execute(key, {action: action}).then(function(token) {
      done(token);
    }).catch(function(err) {
      done("ERR " + err);
    });
  });
}
if (typeof grecaptcha === "undefined") {
  const script = document.createElement("script");
  script.src = "https://www.google.com/recaptcha/api.js?render=" + encodeURIComponent(key);
  script.onload = run;
  script.onerror = function() { done("ERR script"); };
  document.head.appendChild(script);
} else {
  run();
}
"""

_PAY_METHODS = {
    "card": ("gmo_pay_method",),
    "store": ("cvs_pay_method", "cvs_lottery_preview"),
}
_CVS_PAY_METHODS = ("preview", "cvs_pay_method", "cvs_lottery_preview")
_AUTH_TIMEOUT_SEC = 600


class Application:
    def __init__(self, driver, ticket_page):
        self.driver = driver
        self.ticket_page = ticket_page
        self.recaptcha_key = None

    def execute_application(self):
        fire_at = (FIRE_AT or "").strip()
        target_ts = parse_fire_at(fire_at) if fire_at else None
        if target_ts is not None:
            self.wait_until_httpx(target_ts)

        with HttpxClient(self.driver) as httpx_client:
            self.warmup(httpx_client)
            self.wait_until_fire(httpx_client, target_ts)

            apply_url = self.fetch_apply_url(httpx_client)
            print(apply_url)
            form_url, form_html = self.open_form(httpx_client, apply_url)
            response = self.submit_entry(httpx_client, form_url, form_html)
            response = self.submit_confirmation(httpx_client, response)
            target = self.external_target(response)
            if target is not None:
                url, text = self.handoff_to_browser(httpx_client, target)
                self.report_page(url, text)
                return
            self.report_result(response)

    def warmup(self, httpx_client):
        print("ウォームアップ開始")
        try:
            httpx_client.get(self.ticket_page)
            print("ウォームアップ完了")
        except Exception as error:
            print(f"ウォームアップ失敗（続行します）: {error}")
        self.preload_recaptcha()

    def preload_recaptcha(self):
        """発火後のトークン取得を速くするため、ブラウザに reCAPTCHA を読み込んでおく"""
        try:
            self.ensure_recaptcha_page(RECAPTCHA_SITE_KEY)
            self.driver.set_script_timeout(20)
            token = self.driver.execute_async_script(
                _RECAPTCHA_JS, RECAPTCHA_SITE_KEY, "warmup")
            if not isinstance(token, str) or token.startswith("ERR"):
                raise Exception(token)
            print("reCAPTCHA読み込み完了")
        except Exception as error:
            print(f"reCAPTCHA読み込み失敗（発火後に読み込みます）: {error}")

    def ensure_recaptcha_page(self, site_key):
        """reCAPTCHA を動かす tiget のページを用意する。別のキーで読み込み済みなら開き直す"""
        current = self.driver.current_url or ""
        if "tiget.net" not in current or self.recaptcha_key not in (None, site_key):
            self.driver.get(DOMAIN + "/")
        self.recaptcha_key = site_key

    def refresh_connection(self, httpx_client):
        print("\n接続を温め直します")
        started = time.perf_counter()
        httpx_client.get(self.ticket_page, timeout=1.0)
        elapsed_ms = (time.perf_counter() - started) * 1000
        print(f"\n接続を温め直しました ({elapsed_ms:.0f}ms)")

    def wait_until_httpx(self, target_ts):
        open_at = target_ts - HTTPX_LEAD_SEC
        left = open_at - PreciseClock().now()
        if left <= 0:
            print("HTTPX開始時刻を過ぎているため、すぐに開始します")
            return

        shown = datetime.fromtimestamp(open_at, JST)
        shown_text = shown.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        print(
            f"HTTPX開始予定: {shown_text} JST"
            f"（発火の{HTTPX_LEAD_SEC}秒前）"
        )
        wait_until(open_at, PreciseClock(), label="HTTPX開始")

    def wait_until_fire(self, httpx_client, target_ts):
        if target_ts is not None:
            shown = datetime.fromtimestamp(target_ts, JST)
            shown_text = shown.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            print(f"発火予定: {shown_text} JST")
            wait_until(
                target_ts,
                PreciseClock(),
                early=FIRE_EARLY_MS / 1000,
                keepalive=lambda: self.refresh_connection(httpx_client),
            )
            return

        if MANUAL_PAGE_TRANSITION:
            input("Enterで次の操作に進みます: ")
            print("次の操作に進みます")

    def fetch_apply_url(self, httpx_client):
        interval = RETRY_INTERVAL_MS / 1000
        start = time.perf_counter()
        deadline = start + RETRY_TIMEOUT_SEC
        next_at = start
        attempt = 0
        last_error = None

        while True:
            attempt += 1
            try:
                response = httpx_client.get_response(self.ticket_page)
                if "sign_in" in str(response.url):
                    raise Exception(
                        "セッション切れです。ログインし直してください")
                url = self.get_apply_url(response.text)
                elapsed_ms = (time.perf_counter() - start) * 1000
                print(f"ボタン検出 ({attempt}回目, {elapsed_ms:.0f}ms)")
                return url
            except Exception as error:
                if "セッション切れ" in str(error):
                    raise
                last_error = error
                if attempt == 1 or attempt % 10 == 0:
                    print(f"リトライ中 ({attempt}回目): {error}")

            if time.perf_counter() >= deadline:
                raise Exception(
                    "受付ボタンが見つかりません "
                    f"({attempt}回試行): {last_error}"
                )

            next_at += interval
            time.sleep(max(0.0, next_at - time.perf_counter()))

    def get_apply_url(self, ticket_page_html):
        tree = html.fromstring(ticket_page_html)
        buttons = tree.cssselect(APPLY_TICKET_CSS_SELECTOR)
        if len(buttons) <= APPLICATION_TICKET_SELECT_INDEX:
            raise Exception("受付ボタンが見つかりません")
        button = buttons[APPLICATION_TICKET_SELECT_INDEX]
        classes = (button.get("class") or "").split()
        if "is-available" not in classes:
            raise Exception("受付ボタンがまだ有効ではありません")
        links = button.cssselect("a[href]")
        if not links:
            raise Exception("受付ボタンのリンクがありません")
        return urljoin(DOMAIN, links[0].get("href"))

    def open_form(self, httpx_client, apply_url):
        response = httpx_client.get_response(
            apply_url, headers={"Referer": self.ticket_page})
        if "sign_in" in str(response.url):
            raise Exception("セッション切れです。ログインし直してください")
        tree = html.fromstring(response.text)
        if not tree.cssselect("form#new_audience"):
            self.save_debug("debug_form.html", response.text)
            raise Exception(
                "受付フォーム(form#new_audience)が見つかりません "
                f"url={response.url} body保存先=debug_form.html"
            )
        print(f"受付フォーム: {response.url}")
        return str(response.url), response.text

    def submit_entry(self, httpx_client, form_url, form_html):
        tree = html.fromstring(form_html)
        response = self.submit_form(
            httpx_client,
            form_url,
            tree,
            button_id="submitBtn",
            prepare=self.apply_pay_method,
        )
        print(f"受付送信: {response.status_code} {response.url}")
        return response

    def apply_pay_method(self, form, pairs):
        """
        カード/コンビニを選べる受付で、ブラウザの JS と同じく
        送信先と [payment_method] を選んだ支払い方法に合わせる。
        選択肢がない受付ではフォームのまま送る。
        """
        offered = [
            radio.get("value")
            for radio in form.getroottree().getroot().cssselect(
                "input[type='radio'][name='pay_method']")
            if radio.get("disabled") is None
        ]
        if not offered:
            return None

        pay_type = (PAY_TYPE or "").strip().lower()
        if pay_type not in _PAY_METHODS:
            raise ValueError(
                f"PAY_TYPE は 'card' か 'store' を指定してください: {PAY_TYPE!r}")
        chosen = next(
            (value for value in _PAY_METHODS[pay_type] if value in offered),
            None,
        )
        if chosen is None:
            raise Exception(
                f"この受付では PAY_TYPE={pay_type!r} を選べません "
                f"(選択肢: {', '.join(offered)})"
            )

        payment = "cvs" if chosen in _CVS_PAY_METHODS else "credit"
        if self.pair_value(pairs, "pay_method") is not None:
            self.set_pair(pairs, "pay_method", chosen)
        self.set_pair(pairs, "[payment_method]", payment)
        print(f"支払い方法: {chosen}")
        return f"/home/tickets/{chosen}"

    def submit_store_select(self, httpx_client, response):
        tree = html.fromstring(response.text)
        if not tree.cssselect("form#ticket_cvs_form"):
            return response

        def choose_store(form, pairs):
            offered = [
                radio.get("value")
                for radio in form.cssselect(
                    "input[type='radio'][name='[payment][cvs_code]']")
            ]
            if STORE_ID not in offered:
                raise Exception(
                    f"STORE_ID={STORE_ID!r} は選べません "
                    f"(選択肢: {', '.join(offered)})"
                )
            self.set_pair(pairs, "[payment][cvs_code]", STORE_ID)
            return None

        print(f"コンビニ選択: {STORE_ID}")
        selected = self.submit_form(
            httpx_client,
            str(response.url),
            tree,
            button_id="ticket_cvs_submit",
            prepare=choose_store,
        )
        print(f"コンビニ送信: {selected.status_code} {selected.url}")
        return selected

    def submit_card(self, httpx_client, response):
        """
        登録済みカードで送る。ブラウザも登録済みカード選択中は
        GMO のトークンを作らず、card_id と card_name を付けて送るだけ。
        """
        tree = html.fromstring(response.text)
        if not self.is_card_page(tree):
            return response

        infos = tree.cssselect(".card-image-box-selected .option-card-info")
        if not infos:
            infos = tree.cssselect(".card-image-box-registed .option-card-info")
        if not infos:
            self.save_debug("debug_payment.html", response.text)
            raise Exception(
                "登録済みのカードがありません。"
                "TIGET のマイページでカードを登録してから実行してください。"
                " body保存先=debug_payment.html"
            )
        info = infos[0]
        box = info.getparent()
        while box is not None and "card-image-box" not in (box.get("class") or ""):
            box = box.getparent()
        card_id = (info.get("value") or "").split(",")[0].strip()
        names = box.cssselect("#use_card_name") if box is not None else []
        card_name = names[0].get("value") if names else ""

        forms = [
            form for form in tree.cssselect("form")
            if form.cssselect("#shop_id")
        ]
        form = forms[0]
        pairs = self.pairs_from_form(form)
        self.apply_csrf_token(tree, pairs)
        self.set_pair(pairs, "card_id", card_id)
        self.set_pair(pairs, "card_name", card_name)
        self.set_pair(pairs, "token", "")
        self.set_pair(pairs, "token_eror", "")
        commit = self.commit_value(form, "")
        if commit is not None:
            pairs.append(("commit", commit))

        print(f"登録済みカードで送信: card_id={card_id} {card_name}")
        page_url = str(response.url)
        sent = self.post_pairs(
            httpx_client, page_url,
            urljoin(page_url, form.get("action") or page_url), pairs)
        print(f"カード送信: {sent.status_code} {sent.url}")
        return sent

    def submit_confirmation(self, httpx_client, response):
        response = self.submit_store_select(httpx_client, response)
        response = self.submit_card(httpx_client, response)
        tree = html.fromstring(response.text)
        if self.is_card_page(tree):
            self.save_debug("debug_payment.html", response.text)
            raise Exception(
                "カード画面から進めませんでした。 body保存先=debug_payment.html")
        if not tree.cssselect(f"#{CONFIRMATION_BUTTON_ID}"):
            return response

        print(f"確認ページ: {response.url}")
        confirmed = self.submit_form(
            httpx_client,
            str(response.url),
            tree,
            button_id=CONFIRMATION_BUTTON_ID,
        )
        print(f"確認送信: {confirmed.status_code} {confirmed.url}")
        return confirmed

    def submit_form(self, httpx_client, page_url, tree, button_id,
                    prepare=None):
        form = self.find_form(tree, button_id)
        pairs = self.pairs_from_form(form)
        self.apply_csrf_token(tree, pairs)
        action_path = prepare(form, pairs) if prepare else None
        self.apply_name(pairs)
        self.apply_volume(pairs)
        self.apply_questionnaire(form, pairs)
        self.apply_introducer(tree, pairs)
        commit = self.commit_value(form, button_id)
        if commit is not None:
            pairs.append(("commit", commit))

        token = self.recaptcha_token(tree)
        if token:
            pairs.append(("recapchaToken", token))

        action = urljoin(
            page_url, action_path or form.get("action") or page_url)
        return self.post_pairs(httpx_client, page_url, action, pairs)

    def post_pairs(self, httpx_client, page_url, action, pairs):
        response = httpx_client.post_form(
            action,
            pairs,
            headers={"Referer": page_url, "Origin": DOMAIN},
        )
        if response.status_code >= 400:
            self.save_debug("debug_submit.html", response.text)
            preview = " ".join(response.text.split())[:300]
            raise Exception(
                f"送信に失敗しました status={response.status_code} "
                f"url={response.url} body={preview!r} "
                "body保存先=debug_submit.html"
            )
        return response

    def find_form(self, tree, button_id):
        buttons = tree.cssselect(f"#{button_id}")
        if buttons:
            element = buttons[0]
            while element is not None and element.tag != "form":
                element = element.getparent()
            if element is not None:
                return element
        forms = tree.cssselect("form#new_audience")
        if not forms:
            raise Exception(f"送信フォームが見つかりません ({button_id})")
        return forms[0]

    def pairs_from_form(self, form):
        pairs = []
        for element in form.cssselect("input, select, textarea"):
            name = element.get("name")
            if not name or element.get("disabled") is not None:
                continue
            tag = element.tag.lower()
            input_type = (element.get("type") or "").lower()
            if tag == "select":
                pairs.append((name, self.select_value(element)))
                continue
            if input_type in ("submit", "button", "image", "file"):
                continue
            if input_type in ("checkbox", "radio"):
                if element.get("checked") is None:
                    continue
            pairs.append((name, element.get("value") or ""))
        return pairs

    def apply_csrf_token(self, tree, pairs):
        """
        フォーム埋め込みのトークンは元の送信先専用なので、
        ブラウザの Rails UJS と同じく meta の csrf-token に差し替える。
        """
        metas = tree.cssselect("meta[name='csrf-token']")
        token = metas[0].get("content") if metas else None
        if token and self.pair_value(pairs, "authenticity_token") is not None:
            self.set_pair(pairs, "authenticity_token", token)

    def select_value(self, select_el):
        selected = [
            option for option in select_el.cssselect("option")
            if option.get("selected") is not None
        ]
        if selected:
            return selected[0].get("value") or ""
        options = select_el.cssselect("option")
        if not options:
            return ""
        return options[0].get("value") or ""

    def apply_name(self, pairs):
        current = self.pair_value(pairs, "audience[name]")
        if current is None or current.strip():
            return
        if NAME:
            self.set_pair(pairs, "audience[name]", NAME)

    def apply_volume(self, pairs):
        if not VOLUME:
            return
        if self.pair_value(pairs, "audience[volume]") is None:
            return
        self.set_pair(pairs, "audience[volume]", str(VOLUME))

    def apply_questionnaire(self, form, pairs):
        """
        受付フォームの DOM からアンケートを読み取り、CLI で回答して送信データに入れる。
        必須の質問だけ聞く。グループ名・アーティスト名に一致する選択肢を初期選択にする。
        """
        questions = [
            question
            for item in form.cssselect(".event-questionnaire__items")
            for question in [self.parse_question(item)]
            if question is not None
        ]
        if not questions:
            return

        print("=" * 50)
        print("アンケート回答")
        print("=" * 50)
        for question in questions:
            if not question["required"]:
                print(f"任意質問をスキップ: {question['label']}")
                continue
            answer = self.prompt_question(question)
            name = question["name"]
            if question["type"] == "checkbox":
                pairs[:] = [pair for pair in pairs if pair[0] != name]
                pairs.extend((name, value) for value in answer)
            else:
                self.set_pair(pairs, name, answer)

    def parse_question(self, item):
        labels = item.cssselect(".event-questionnaire__label")
        label = " ".join(labels[0].text_content().split()) if labels else ""
        required = bool(labels) and "c-required" in (labels[0].get("class") or "")

        selects = item.cssselect("select[name]")
        if selects:
            options = [
                {"value": option.get("value"),
                 "text": " ".join(option.text_content().split())}
                for option in selects[0].cssselect("option")
                if option.get("value")
            ]
            return {"label": label, "required": required, "type": "select",
                    "name": selects[0].get("name"), "options": options}

        choices = item.cssselect(
            "input[type='radio'][name], input[type='checkbox'][name]")
        if choices:
            options = []
            for choice in choices:
                text = ""
                if choice.get("id"):
                    found = item.cssselect(f"label[for='{choice.get('id')}']")
                    if found:
                        text = " ".join(found[0].text_content().split())
                options.append({"value": choice.get("value") or "",
                                "text": text or choice.get("value") or ""})
            return {"label": label, "required": required,
                    "type": (choices[0].get("type") or "").lower(),
                    "name": choices[0].get("name"), "options": options}

        texts = item.cssselect("textarea[name], input[type='text'][name]")
        if texts:
            return {"label": label, "required": required, "type": "text",
                    "name": texts[0].get("name"), "options": []}

        print(f"未対応の質問形式をスキップ: {label}")
        return None

    def prompt_question(self, question):
        print("-" * 50)
        print(question["label"])
        needles = [
            text.strip() for text in (GROUP_NAME, ARTIST_NAME)
            if text and text.strip()
        ]
        options = question["options"]

        if question["type"] in ("select", "radio") and options:
            default = next(
                (option["value"] for option in options
                 if option["text"] in needles),
                None,
            )
            selected = questionary.select(
                "選択してください",
                choices=[
                    questionary.Choice(title=option["text"], value=option["value"])
                    for option in options
                ],
                default=default,
                instruction="↑↓で移動 / Enterで決定 / Ctrl+Cで中断",
            ).ask()
            if selected is None:
                raise KeyboardInterrupt("アンケート入力を中断しました")
            print(f"  → {selected}")
            return selected

        if question["type"] == "checkbox" and options:
            while True:
                selected = questionary.checkbox(
                    "選択してください（複数可）",
                    choices=[
                        questionary.Choice(
                            title=option["text"], value=option["value"],
                            checked=option["text"] in needles)
                        for option in options
                    ],
                    instruction="↑↓で移動 / Spaceで選択 / Enterで決定 / Ctrl+Cで中断",
                ).ask()
                if selected is None:
                    raise KeyboardInterrupt("アンケート入力を中断しました")
                if selected:
                    print(f"  → {', '.join(selected)}")
                    return selected
                print("必須項目です。1つ以上選択してください。")

        while True:
            raw = questionary.text(
                "回答を入力（Ctrl+Cで中断）",
                default=ARTIST_NAME or "",
            ).ask()
            if raw is None:
                raise KeyboardInterrupt("アンケート入力を中断しました")
            if raw.strip():
                print(f"  → {raw.strip()}")
                return raw.strip()
            print("必須項目です。内容を入力してください。")

    def apply_introducer(self, tree, pairs):
        payment = self.pair_value(pairs, "[payment_method]") or ""
        is_cvs = payment == "cvs"
        use_name = is_cvs or self.introducer_flag(tree, "name")
        use_tell = is_cvs or self.introducer_flag(tree, "tell")
        use_address = self.introducer_flag(tree, "adress")

        if (
            is_cvs
            and self.pair_value(pairs, "audience[introducer_name_kana]") is not None
            and self.has_id(tree, "introducer_kana_family_name")
            and self.has_id(tree, "introducer_kana_first_name")
        ):
            family = self.value_by_id(tree, "introducer_kana_family_name")
            first = self.value_by_id(tree, "introducer_kana_first_name")
            kana = ""
            if family.strip() and first.strip():
                kana = f"{family.strip()} {first.strip()}"
            self.set_pair(pairs, "audience[introducer_name_kana]", kana)

        if (
            use_name
            and self.pair_value(pairs, "audience[introducer_name]") is not None
            and self.has_id(tree, "introducer_family_name")
            and self.has_id(tree, "introducer_first_name")
        ):
            family = self.value_by_id(tree, "introducer_family_name")
            first = self.value_by_id(tree, "introducer_first_name")
            name = ""
            if family.strip() and first.strip():
                name = f"{family.strip()} {first.strip()}"
            self.set_pair(pairs, "audience[introducer_name]", name)

        if (
            use_tell
            and self.pair_value(pairs, "audience[introducer_tell]") is not None
            and self.has_id(tree, "introducer_tell_1")
        ):
            parts = [
                self.value_by_id(tree, f"introducer_tell_{index}").strip()
                for index in (1, 2, 3)
            ]
            tell = "-".join(parts) if all(parts) else ""
            self.set_pair(pairs, "audience[introducer_tell]", tell)

        if (
            use_address
            and self.pair_value(pairs, "audience[introducer_adress]") is not None
            and self.has_id(tree, "introducer_postal")
            and self.has_id(tree, "introducer_adresses")
        ):
            postal = self.value_by_id(tree, "introducer_postal").strip()
            address = self.value_by_id(tree, "introducer_adresses").strip()
            formatted = ""
            if postal and address:
                formatted = f"〒{postal[:3]}-{postal[3:]}　{address}"
            self.set_pair(pairs, "audience[introducer_adress]", formatted)

    def introducer_flag(self, tree, kind):
        attr = f"data-audience-form-use-introducer-{kind}-value"
        elements = tree.cssselect(f"[{attr}]")
        if not elements:
            return False
        return elements[0].get(attr) == "true"

    def has_id(self, tree, element_id):
        return bool(tree.cssselect(f"#{element_id}"))

    def value_by_id(self, tree, element_id):
        elements = tree.cssselect(f"#{element_id}")
        if not elements:
            return ""
        return elements[0].get("value") or ""

    def commit_value(self, form, button_id):
        buttons = form.cssselect(f"#{button_id}") if button_id else []
        if buttons:
            return buttons[0].get("value") or ""
        for element in form.cssselect(
                "input[name='commit'], button[name='commit']"):
            if (element.get("name") or "") == "back":
                continue
            return element.get("value") or ""
        return None

    def recaptcha_token(self, tree):
        keys = tree.cssselect("#audience_recapcha_api_key")
        actions = tree.cssselect("#audience_action_name")
        if not keys or not actions:
            return None
        site_key = keys[0].get("value") or ""
        action = actions[0].get("value") or ""
        if not site_key or not action:
            return None

        self.ensure_recaptcha_page(site_key)
        self.driver.set_script_timeout(20)
        token = self.driver.execute_async_script(
            _RECAPTCHA_JS, site_key, action)
        if not isinstance(token, str) or token.startswith("ERR") or len(token) < 20:
            raise Exception(f"reCAPTCHAトークンを取得できませんでした: {token}")
        print(f"reCAPTCHA取得 action={action}")
        return token

    def is_card_page(self, tree):
        return bool(tree.cssselect(
            "#card_number, #shop_id, input[name='shop_id']"))

    def external_target(self, response):
        """
        カードの本人認証など、tiget の外へ進む応答なら行き先を返す。
        ("redirect", url) か ("form", html)。tiget 内なら None。
        """
        if response.is_redirect:
            location = urljoin(
                str(response.url), response.headers.get("location") or "")
            if not is_follow_host(location):
                return "redirect", location
            return None
        if not response.text.strip():
            return None
        # 本人認証へは自動送信フォームで進む。tiget の通常ページにある外部フォームは除く
        if "submit()" not in response.text:
            return None
        tree = html.fromstring(response.text)
        for form in tree.cssselect("form[action]"):
            action = urljoin(str(response.url), form.get("action"))
            if action.startswith("http") and not is_follow_host(action):
                return "form", response.text
        return None

    def handoff_to_browser(self, httpx_client, target):
        """本人認証をブラウザで行い、tiget に戻ってきたページを返す"""
        kind, value = target
        print("=" * 50)
        print("カードの本人認証に進みます。ブラウザで認証を完了してください")
        print("=" * 50)
        if "tiget.net" not in (self.driver.current_url or ""):
            self.driver.get(DOMAIN + "/")
        httpx_client.copy_cookies_to_driver(self.driver)
        if kind == "redirect":
            self.driver.get(value)
        else:
            self.driver.execute_script(
                "document.open(); document.write(arguments[0]); document.close();",
                value,
            )

        deadline = time.time() + _AUTH_TIMEOUT_SEC
        left_tiget = False
        while time.time() < deadline:
            current = self.driver.current_url or ""
            on_tiget = is_follow_host(current) and "queue-it" not in current
            if not on_tiget:
                left_tiget = True
            elif left_tiget:
                time.sleep(1.0)
                print("本人認証から tiget に戻りました")
                return self.driver.current_url, self.driver.page_source
            time.sleep(0.5)
        raise Exception(
            f"本人認証が {_AUTH_TIMEOUT_SEC // 60} 分以内に完了しませんでした")

    def report_result(self, response):
        self.report_page(str(response.url), response.text)

    def report_page(self, url, text):
        tree = html.fromstring(text)
        title = (tree.findtext(".//title") or "").strip()
        errors = self.extract_errors(tree)
        still_confirm = bool(tree.cssselect(f"#{CONFIRMATION_BUTTON_ID}"))
        still_entry = bool(tree.cssselect("#submitBtn")) and not still_confirm
        print("=" * 50)
        if errors or still_confirm or still_entry:
            self.save_debug("debug_result.html", text)
            print("【申込結果】失敗")
            print(f"遷移先: {url}")
            if title:
                print(f"ページタイトル: {title}")
            if errors:
                print("理由:")
                for error in errors:
                    print(f"  - {error}")
            elif still_confirm:
                print("理由: 確認画面のまま進みませんでした")
            elif still_entry:
                print("理由: 受付フォームから進みませんでした")
            print("詳細HTML: debug_result.html")
            print("=" * 50)
            raise Exception("申込失敗")

        headings = []
        for element in tree.cssselect("h1, h2"):
            heading = " ".join(element.text_content().split())
            if heading and heading not in headings:
                headings.append(heading)
        completed = datetime.fromtimestamp(PreciseClock().now(), JST)
        completed_text = completed.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        print("【申込結果】送信完了")
        print(f"完了時刻: {completed_text} JST")
        print(f"遷移先: {url}")
        if title:
            print(f"ページタイトル: {title}")
        for heading in headings[:3]:
            print(heading)
        print("=" * 50)

    def extract_errors(self, tree):
        errors = []
        for element in tree.cssselect(
            ".error-message, .alert-danger, #error_explanation li, "
            ".flash-error, .form-error, .c-toast--error .c-toast__body"
        ):
            text = " ".join(element.text_content().split())
            if text and text not in errors:
                errors.append(text)
        return errors

    def pair_value(self, pairs, name):
        for key, value in pairs:
            if key == name:
                return value
        return None

    def set_pair(self, pairs, name, value):
        found = False
        for index, (key, _) in enumerate(pairs):
            if key == name:
                pairs[index] = (name, value)
                found = True
        if not found:
            pairs.append((name, value))

    def save_debug(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
