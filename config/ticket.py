# True: FIRE_AT が空のときだけ、ウォームアップ後に Enter 待ち
MANUAL_PAGE_TRANSITION = True

# 発火時刻 (JST)。空文字なら発火待ちをせず、上の Enter 待ちになる
# 形式: 2026-11-23 14:00:00.000
FIRE_AT = ""
FIRE_EARLY_MS = 0
# 発火の何秒前に HTTPX を開始するか
HTTPX_LEAD_SEC = 30
RETRY_INTERVAL_MS = 100
RETRY_TIMEOUT_SEC = 30

TICKET_PAGE = "https://tiget.net/events/539245"
APPLY_TICKET_CSS_SELECTOR = (
    ".pg-event__ordering__program__ticket div.c-ordering-btn")
# 0からスタート
APPLICATION_TICKET_SELECT_INDEX = 1
# 申込枚数。フォームの初期値を使うときは 0
VOLUME = 1
# 事前払いの支払い方法。card = クレジットカード | store = コンビニ払い
# 予約（当日払い）の受付では使わない
PAY_TYPE = "store"
# コンビニ払いの店舗
# 10002=ファミリーマート / 10001=ローソン / 10005=ミニストップ
# 10008=セイコーマート / 00006=デイリーヤマザキ
STORE_ID = "10002"
# 確認画面の送信ボタン
CONFIRMATION_BUTTON_ID = "submitBtn-nonagree"
