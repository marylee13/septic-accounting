# Учёт откачки септиков (Streamlit + Google Sheets)

Приложение для предпринимателя: заявки, база клиентов, рекомендации по загрузке машин, очередь на несколько дней.

## Деплой на Streamlit Community Cloud

1. Зайдите на https://share.streamlit.io и войдите через GitHub.
2. **Create appCreate app** → **Yup, I have an app**.
3. Repository: `marylee13/septic-accounting`
4. Branch: `main`
5. Main file path: `septic_app.py`
6. Advanced settings → Secrets (см. ниже).
7. Deploy.

## Настройка Google Sheets

1. Создайте пустую Google-таблицу.
2. Google Cloud Console → создайте Service Account → скачайте JSON.
3. Поделитесь таблицей с email сервисного аккаунта (права Редактор).
4. В Streamlit Secrets:

```toml
[gcp_service_account]
type = "service_account"
project_id = "..."
private_key_id = "..."
private_key = "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n"
client_email = "...@....iam.gserviceaccount.com"
client_id = "..."
auth_uri = "https://accounts.google.com/o/oauth2/auth"
token_uri = "https://oauth2.googleapis.com/token"
auth_provider_x509_cert_url = "https://www.googleapis.com/oauth2/v1/certs"
client_x509_cert_url = "..."

[gsheets]
spreadsheet_id = "ID_ВАШЕЙ_ТАБЛИЦЫ"
```

Приложение само создаст листы clients, orders, daily_settings.

## Возможности
- Новая заявка + повторные клиенты
- Выбор машин 10+10 / 10+12 / 10+10+12
- Рекомендации объединения заявок
- Очередь на 7 дней
- Отчёт по выручке
- Красноярское время
