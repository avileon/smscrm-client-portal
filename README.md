# smscrm Client Portal — אזור אישי ללקוחות

```
לקוח ──► insfm.co.il (WP plugin) ──תור──◄ סוכן Windows (Playwright) ──► app.smscrm.co.il
          [ת.ז + 4 ספרות טלפון]      polling HTTPS יוצא בלבד        login + חיפוש + טבלת פוליסות
```

| תיקייה | מה |
|---|---|
| `portal/index.html` | דף האזור האישי (RTL). עובד ב-3 מצבים: פתיחה ישירה = mock, דרך הסוכן = local, דרך WP = production |
| `agent/agent.py` | הסוכן: `recon` / `lookup` / `serve` / `worker` |
| `wp-plugin/insfm-client-portal/` | תוסף: REST queue + שורטקוד `[insfm_client_portal]` + הגדרות |

## דמו (5 דק׳, Windows)
1. `agent\install.bat` (Python 3.10+)
2. `agent\demo.bat` → נפתח `http://127.0.0.1:8765`
3. ת.ז `123456782` / טלפון `4567`, או `000000018` / `4321`

## חיבור ל-smscrm אמיתי
1. `setx SMSCRM_USER "..."` · `setx SMSCRM_PASS "..."` (לא בקובץ)
2. `agent\recon.bat` → דפדפן גלוי. להתחבר, לפתוח לקוח, לשונית פוליסות, לסגור.
   נשמר ב-`agent\recon\`: צילומים, HTML, וכל תשובות ה-XHR/JSON.
3. לפי recon לעדכן `config.json`:
   - אם יש XHR עם פוליסות → `api_capture.url_contains` (יציב יותר מ-DOM)
   - אחרת `selectors.*` + `column_map`
   - אם יש URL ישיר ללקוח → `search_url_template`, למשל `https://app.smscrm.co.il/Customer?tz={id}`
4. בדיקה: `python agent.py lookup --id <ת.ז אמיתית>`
5. `python agent.py serve` (בלי `--mock`) — דמו על נתונים אמיתיים, מקומי בלבד.

## Production
1. להעלות `wp-plugin/insfm-client-portal` ל-`wp-content/plugins`, להפעיל.
2. הגדרות → "אזור אישי – smscrm": להעתיק מפתח סוכן ל-`config.json → worker.agent_key`, למלא וואטסאפ סוכן.
3. דף באתר עם `[insfm_client_portal]` (או קישור ישיר `/?insfm-portal=1`).
4. במחשב: `worker.bat` (ריסטארט אוטומטי). להפעלה עם Windows: Task Scheduler → At log on → `worker.bat`.
5. uPress: להחריג `/?insfm-portal=1` ו-`/wp-json/insfm-portal/*` מקאש.

## אבטחה / פרטיות
- ת.ז נבדקת בספרת ביקורת; 4 ספרות טלפון מאומתות מול ה-CRM; אותה הודעת שגיאה לת.ז לא קיימת וטלפון שגוי.
- Rate limit: 8 ניסיונות / 10 דק׳ / IP (אתר + סוכן).
- באתר: job חי 5 דק׳, תוצאה נמחקת אחרי קריאה אחת, טוקן חד-פעמי, ת.ז לא נשמרת אחרי מענה.
- בדפדפן: זיכרון בלבד, ניתוק אחרי 10 דק׳ חוסר פעילות, noindex.
- הסוכן: רק HTTPS יוצא, אין פורט פתוח. `session_state.json` = עוגיות smscrm — לא לשתף.
- **לפני עלייה לאוויר**: להחליף/להוסיף OTP ב-SMS (ת.ז + 4 ספרות ניתנים לניחוש עבור מי שמכיר את הלקוח). נתוני ביטוח = מידע רגיש לפי תקנות אבטחת מידע; לעדכן מדיניות פרטיות ולוודא שתנאי השימוש של smscrm מתירים אוטומציה.

## ידוע / פתוח
- הסלקטורים ב-config הם ניחוש גנרי — חייבים כיול מ-recon.
- 2FA/קאפצ׳ה בלוגין של smscrm יחייבו כניסה ידנית חד-פעמית (`recon` שומר session).
- התוסף נבדק syntax בלבד, לא מול WP חי.
