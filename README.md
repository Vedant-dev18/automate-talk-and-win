# Automate Talk and Win

Direct CLI automation for:
1. **Excel/CSV → Google Sheets** syncing (`runner.py`)
2. **Bulk Automated WhatsApp Messaging** from Excel/CSV or Google Sheets via the official **Meta WhatsApp Business Cloud API** (`whatsapp_runner.py`)

## Key Files
- `whatsapp_runner.py` — bulk WhatsApp sender (reads sheet, normalizes phones, deduplicates, sends via Meta Cloud API, writes `wa_status` / `wa_message_id` / `wa_sent_at` / `wa_error` back to the sheet)
- `whatsapp_engine.py` — phone normalization, dynamic message/program/FAQ rendering, Meta Cloud API client with retries
- `whatsapp_config.json` — editable company details, welcome message, programs, pricing, FAQ replies, and sheet source
- `runner.py` — direct **Excel/CSV ↔ Google Sheets** CLI runner (`--check`, `--every-minutes`)
- `sheets_engine.py` — supports `.xlsx`, `.xlsm`, `.xls`, `.csv`, and Google Sheets
- `job_excel_to_gsheet.json` — sample **Excel → Google Sheet** sync config
- `sample_data/sample_leads.xlsx` — sample multi-sheet Excel workbook (`Leads`, `Customers`)

## 1. Bulk WhatsApp Automation Setup (Meta Cloud API)

1. **Get Meta WhatsApp Cloud API credentials:**
   - Go to [Meta for Developers](https://developers.facebook.com/apps/) → Create/Open a **Business** app → add **WhatsApp**.
   - Copy your **Phone Number ID** and **Access Token** (use a Permanent System User token for production).
   - Paste them into `.env`:
     ```env
     WHATSAPP_ACCESS_TOKEN=your_token_here
     WHATSAPP_PHONE_NUMBER_ID=your_phone_number_id_here
     WHATSAPP_API_VERSION=v21.0
     DEFAULT_COUNTRY_CODE=91
     ```
2. **Create an approved Message Template (for bulk/first-time outreach):**
   - Meta requires an approved **template** (`"message_type": "template"` in `whatsapp_config.json`) when messaging customers who haven't messaged you in the last 24 hours.
   - Example template body with 5 variables (`{{1}}`..`{{5}}`):
     ```
     Hi {{1}}! Welcome to {{2}}. Program: {{3}}. Pricing: {{4}}. {{5}}
     ```
   - Set `"meta_template.name"` in `whatsapp_config.json` to match your approved template name.
3. **Customize your company info & sheet source:**
   - Edit `whatsapp_config.json` (`company`, `programs`, `faq`, `text_template`, and `source`).
   - Any row with a `program` column pulls its matching details/price from `programs`.
   - Any row with a `question`/`query`/`inquiry` column appends a matching reply from `faq`.
4. **Preview first (no real messages sent):**
   ```powershell
   python whatsapp_runner.py --config whatsapp_config.json --dry-run
   ```
5. **Send a small test batch, then run full or scheduled:**
   ```powershell
   python whatsapp_runner.py --config whatsapp_config.json --limit 5
   python whatsapp_runner.py --config whatsapp_config.json
   python whatsapp_runner.py --config whatsapp_config.json --every-minutes 5
   ```

> **Note:** Only message customers who have opted in to receive WhatsApp updates from your business, and respect Meta's messaging limits to keep your number healthy.

## 2. Real-Time WhatsApp Auto-Reply Webhook

1. Set a secret verify token in `.env`:
   ```env
   WHATSAPP_VERIFY_TOKEN=my_secret_token_123
   WHATSAPP_APP_SECRET=optional_meta_app_secret
   ```
2. Test auto-reply matching locally (no server/Meta needed):
   ```powershell
   python whatsapp_webhook.py --test-reply "What is the price of Pro?"
   ```
3. Start the webhook server:
   ```powershell
   python whatsapp_webhook.py --port 8000
   ```
4. Expose port `8000` with HTTPS (e.g., `ngrok http 8000`, Cloudflare Tunnel, or deploy to Render/Railway/VPS), then in **Meta Developers → WhatsApp → Configuration → Webhook**:
   - **Callback URL:** `https://<your-domain>/webhook`
   - **Verify Token:** same value as `WHATSAPP_VERIFY_TOKEN`
   - Subscribe to the **`messages`** webhook field.

## 3. Excel/CSV → Google Sheets Sync

1. Save your Google Cloud service account key at `credentials/service_account.json`.
2. Share your target Google Sheet with the JSON's `client_email` (**Editor**).
3. Update `job_excel_to_gsheet.json` with your Google Sheet URL or ID.
4. Test and run:
   ```powershell
   python runner.py --job job_excel_to_gsheet.json --check
   python runner.py --job job_excel_to_gsheet.json
   ```
