from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC


class Auth:
    def __init__(self, driver, login_page, email, password):
        self.driver = driver
        self.login_page = login_page
        self.email = email
        self.password = password

    def _scroll_into_view(self, element):
        self.driver.execute_script(
            "arguments[0].scrollIntoView({block: 'center'});", element)

    def login(self):
        """ログインを実行し、ログインページを離れるまで待つ"""
        self.driver.get(self.login_page)
        wait = WebDriverWait(self.driver, 20)

        email_el = wait.until(
            EC.element_to_be_clickable((By.ID, "user_email")))
        self._scroll_into_view(email_el)
        email_el.clear()
        email_el.send_keys(self.email)

        pw_el = wait.until(EC.element_to_be_clickable(
            (By.ID, "user_password")))
        self._scroll_into_view(pw_el)
        pw_el.clear()
        pw_el.send_keys(self.password)

        button = wait.until(
            EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "input[type='submit'][name='commit']")))
        self._scroll_into_view(button)
        self.driver.execute_script("arguments[0].click();", button)

        WebDriverWait(self.driver, 20).until(
            lambda d: self.login_page not in (d.current_url or ""))
        print("ログインが完了しました")
