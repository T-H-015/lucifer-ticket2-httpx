from selenium import webdriver
from selenium.webdriver.chrome.options import Options

from application import Application
from auth import Auth
from config.auth import EMAIL, PASSWORD
from config.page import LOGIN_PAGE
from config.ticket import TICKET_PAGE


def get_driver():
    chrome_options = Options()
    chrome_options.page_load_strategy = "eager"
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--log-level=3")
    chrome_options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 "
        "Safari/537.36")
    driver = webdriver.Chrome(options=chrome_options)
    driver.maximize_window()
    return driver


if __name__ == "__main__":
    driver = get_driver()
    auth = Auth(
        driver=driver,
        login_page=LOGIN_PAGE,
        email=EMAIL,
        password=PASSWORD,
    )
    application = Application(driver=driver, ticket_page=TICKET_PAGE)

    try:
        auth.login()
        application.execute_application()
    except Exception as error:
        print(error)
    finally:
        try:
            input("Enterでブラウザを終了します: ")
        except EOFError:
            pass
        try:
            driver.quit()
        except Exception:
            pass
