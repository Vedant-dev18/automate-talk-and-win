# Project Progress — Automate Talk and Win

**Last updated:** 2026-12-31

## Completed
- **Direct Excel/CSV → Google Sheets engine** (Streamlit web app removed per preference)
  - `sheets_engine.py`: supports `.xlsx`, `.xlsm`, `.xls` (`xlrd` installed), `.csv`, and Google Sheets
  - `runner.py`: supports `--check` dry-run validation and `--every-minutes` loop
  - `sample_data/sample_leads.xlsx`: formatted multi-sheet sample workbook (`Leads`, `Customers`)
  - `job_excel_to_gsheet.json`: template config for Excel → Google Sheet sync
- **Bulk WhatsApp Automation (Meta Cloud API)**
  - `whatsapp_engine.py`: phone normalization, dynamic program/FAQ lookup, Meta template & text payload builder, retries/rate-limiting, auto-reply matcher (`generate_auto_reply`)
  - `whatsapp_runner.py`: reads Excel/CSV/Google Sheets, skips sent/duplicates, writes `wa_status` / `wa_message_id` / `wa_sent_at` / `wa_error` back to the sheet, supports `--dry-run`, `--limit`, `--every-minutes`
  - `whatsapp_webhook.py`: stdlib webhook server (`GET /health`, `GET/POST /webhook`, HMAC verification, `--test-reply`)
  - `whatsapp_config.json`: configured with **Talk and Win**, description, website (`https://www.talkandwin.in`), and **3C Course** (`₹399`, original `₹1,679`)
- **Meta WhatsApp Cloud API Setup (Test Mode Verified)**
  - Meta Business Portfolio created: **Talk and Win**
  - Meta Developer App created: **Automate Talk and Win**
  - Permanent System User Token (`whatsapp-bot`, Admin, never expires) saved privately in `.env`
  - Test Phone Number ID added to `.env`
  - Verified live WhatsApp delivery from Python for both `hello_world` template and custom **Talk and Win** message
  - Meta Message Template `welcome_company_info` (`en`, 5 variables) **APPROVED & ACTIVE**; verified live delivery from Python (`wamid...`)
  - GitHub repository live: `https://github.com/Vedant-dev18/automate-talk-and-win`
  - Verified live Meta Webhook (`Configure Webhooks` ✅) pointing to `whatsapp_webhook.py` via Cloudflare Tunnel (`cloudflared`)
  - App **Published** (`live mode`) and subscribed to WABA (`1793662151702987/subscribed_apps` → `success: true`)
  - **Live real-time WhatsApp auto-reply VERIFIED end-to-end** (incoming `'Price'` → automatic Talk and Win reply delivered on WhatsApp!)
  - **Vercel Serverless deployment ready:** added `api/webhook.py` and `vercel.json` (verified locally: `GET /health` → `200`, `GET /webhook` verification → `200`)
  - Added `--check` flag to `whatsapp_runner.py` to verify Meta token & Phone Number ID cleanly

## Next Steps (When Resuming)
1. **Deploy webhook to Vercel** (24/7, no laptop/Cloudflare tunnel needed): push repo to GitHub (`.env` stays ignored), import on Vercel, add env vars (`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_API_VERSION`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `DEFAULT_COUNTRY_CODE`), then update Meta Callback URL to `https://<your-app>.vercel.app/webhook`.
2. **Confirm `welcome_company_info` is Approved** in WhatsApp Manager, then test sending a template message from Excel/Google Sheets (`python whatsapp_runner.py --config whatsapp_config.json --dry-run` → `--limit 5`).
3. **Add real contact phone number** in `whatsapp_config.json` (currently placeholder `+91-98000-00000`) and any additional courses/FAQs.
4. *(Optional)* Connect Google Sheets by adding `credentials/service_account.json` and setting the sheet URL in `job_excel_to_gsheet.json` / `whatsapp_config.json`.
5. **Go live with official business number** (after #1–#3 are ready): add payment method + Business verification in Meta, register the official number, update `WHATSAPP_PHONE_NUMBER_ID` in `.env` and Vercel env vars.
6. **Team access / shared inbox:** Add teammates in Meta Business Settings → **Users → People** and set up a shared inbox (e.g., Chatwoot / Wati / Interakt / custom view) so multiple team members can view and reply to customer chats from the same Cloud API number.
