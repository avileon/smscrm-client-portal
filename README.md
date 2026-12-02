# smscrm Client Portal — אזור אישי ללקוחות

```
לקוח ──► insfm.co.il (WP plugin) ──תור──◄ סוכן Windows (Playwright) ──► app.smscrm.co.il
          [ת.ז + 4 ספרות טלפון]      polling HTTPS יוצא בלבד        login + חיפוש + טבלת פוליסות
```

| תיקייה | מה |
|---|---|
| `portal/index.html` | דף האזור האישי (RTL). עובד ב-3 מצבים: פתיחה ישירה = mock, דרך הסוכן = local, דרך WP = production |
| `agent/agent.py` | הסוכן: `login` / `lookup` / `serve` / `worker` |
| `wp-plugin/insfm-client-portal/` | תוסף: REST queue + שורטקוד `[insfm_client_portal]` + הגדרות |

## הסוכן (Windows, בלי Python)
1. Releases בריפו → להוריד `smscrm-agent.exe` לתיקייה משלו (למשל `D:\smscrm-agent\`).
2. דאבל-קליק → תפריט:
   - `1` התחברות ל-smscrm (פעם אחת, בחלון כרום/אדג׳ גלוי → הסשן נשמר ב-`session_state.json`)
   - `2` דמו עם נתוני דוגמה · `3` דמו עם נתונים אמיתיים (127.0.0.1 בלבד)
   - `4` בדיקת לקוח לפי ת.ז · `5` worker לאתר
3. משתמש בכרום/אדג׳ המותקנים — אין הורדת דפדפן.

### איך הסוכן קורא את smscrm
מפעיל את האפליקציה עצמה עם הסשן השמור, וקורא את ה-JSON שהיא טוענת:
| דף | תגובה | שימוש |
|---|---|---|
| `/entities/EntitiesListGroups` | `Entities/GetEntitiesListByGroup` | ת.ז → `entity_ID` (נשמר בזיכרון 20 דק׳) |
| `/entities/MainContext/{id}` | `Entities/GetPersonalData` | שם, `entityContactInfo.entity_Mobile_Phone`, אימות `entity_SSN` |
| | `Insurance/GetInsuranceItems` | `entityItemAndForms[].entityItem`: `shM_HEVRA` חברה · `shem_Pol` מוצר · `itemPolNum` · `itemGenPremia` · `itemGenExp` · `item_Is_Archive` |

`lookup --debug` שומר את ה-JSON הגולמי ב-`debug/` לכיול.

## Production
1. להעלות `wp-plugin/insfm-client-portal` ל-`wp-content/plugins`, להפעיל.
2. הגדרות → "אזור אישי – smscrm": להעתיק מפתח סוכן ל-`config.json → worker.agent_key`, למלא וואטסאפ סוכן.
3. דף באתר עם `[insfm_client_portal]` (או קישור ישיר `/?insfm-portal=1`).
4. במחשב: `smscrm-agent.exe worker`. להפעלה עם Windows: Task Scheduler → At log on → `smscrm-agent.exe worker`.
5. uPress: להחריג `/?insfm-portal=1` ו-`/wp-json/insfm-portal/*` מקאש.

## אבטחה / פרטיות
- ת.ז נבדקת בספרת ביקורת; 4 ספרות טלפון מאומתות מול ה-CRM; אותה הודעת שגיאה לת.ז לא קיימת וטלפון שגוי.
- Rate limit: 8 ניסיונות / 10 דק׳ / IP (אתר + סוכן).
- באתר: job חי 5 דק׳, תוצאה נמחקת אחרי קריאה אחת, טוקן חד-פעמי, ת.ז לא נשמרת אחרי מענה.
- בדפדפן: זיכרון בלבד, ניתוק אחרי 10 דק׳ חוסר פעילות, noindex.
- הסוכן: רק HTTPS יוצא, אין פורט פתוח. `session_state.json` = עוגיות smscrm — לא לשתף.
- **לפני עלייה לאוויר**: להחליף/להוסיף OTP ב-SMS (ת.ז + 4 ספרות ניתנים לניחוש עבור מי שמכיר את הלקוח). נתוני ביטוח = מידע רגיש לפי תקנות אבטחת מידע; לעדכן מדיניות פרטיות ולוודא שתנאי השימוש של smscrm מתירים אוטומציה.

## ידוע / פתוח
- שדות `itemGenStatus`/`item_Type` לא ממופים עדיין (סטטוס נגזר מ-archive + תאריך).
- סשן שפג → הסוכן מחזיר שגיאה; להריץ שוב התחברות (תפריט 1).
- התוסף נבדק syntax בלבד, לא מול WP חי.
