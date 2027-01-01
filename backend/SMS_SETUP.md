# Text message setup

Universeaty can send seat alerts by text message, through [Twilio](https://www.twilio.com), as well as an email or in place of it. It is made for using up a fixed amount of Twilio credit: texts are free for users, and they stop by themselves when the credit is nearly gone. Until Twilio is set up, nothing about texts is shown or sent.

## Settings

Set these in `backend/.env` and restart the backend. The first four are required together. If one is missing or any value is invalid, the backend logs what is wrong at startup and sends no texts.

| Variable | Default | Meaning |
| --- | --- | --- |
| `TWILIO_ACCOUNT_SID` | | Starts with `AC` |
| `TWILIO_API_KEY_SID` | | Starts with `SK` |
| `TWILIO_API_KEY_SECRET` | | Shown once, when you create the key |
| `TWILIO_FROM_NUMBER` | | Your Canadian local number, like `+12895550100` |
| `SMS_BUDGET_DOLLARS` | `12` | Most to spend on texts, in total, in US dollars |
| `SMS_COST_DOLLARS` | `0.02` | What one text is assumed to cost |
| `SMS_MIN_BALANCE_DOLLARS` | `1` | Texts stop when the real Twilio balance falls below this |
| `SMS_DAILY_LIMIT` | `3` | Alerts to one number in 24 hours |
| `SMS_TOTAL_LIMIT` | `15` | Alerts to one number, ever, even if it is removed and entered again |
| `SMS_DAILY_LIMIT_ALL` | `100` | Alerts to everyone together in 24 hours |
| `SMS_WATCH_LIMIT` | `2` | Active watches that can have the same number |
| `SMS_SIGN_IN_LIMIT` | `3` | Sign-in codes to one number in 24 hours |
| `SMS_SIGN_IN_LIMIT_ALL` | `30` | Sign-in codes to everyone together in 24 hours. With `0`, nobody can sign in by phone |

`SMS_CODE_LIMIT` and `SMS_CODE_LIMIT_ALL` aren't used any more. You can delete them.

## How it works

- In the Watch popup, people enter an email address, a Canadian mobile number or both. The popup says how many watches can have texts at a time, and the time the number was entered is saved with the watch. Nobody confirms the number, so the limits below also protect people whose number someone else enters.
- **Both:** the text is sent after the email was accepted. Texts have their own queue, so they can't delay or fail an email.
- **Only a number:** the text is the alert, and the watch ends once it is sent. While texts are paused, or a daily limit or the credit is used up, the watch stays pending and is tried again later.
- A number can be on 2 active watches at a time. Further ones are saved by email only, or refused if there is no email address. Watching all sections of a course at once with a number is refused if not all of them have a place, so the popup doesn't ask for a number when there are more than 2. A place is free again after the alert, when the term is over, or when the texts or the watch are stopped, which people can do on the Manage page.
- While texts aren't available, the popup asks only for an email address.
- A number is deleted from a watch when the watch is cancelled, when someone stops its texts on the Manage page or replies STOP, and an hour or two after the alert. The limits are counted from keyed hashes, which are kept.
- Sections that open together are one text of one segment (136 characters, [Twilio's limit for a Canadian long code](https://www.twilio.com/en-us/guidelines/ca/sms)).
- Nothing is sent twice. If Twilio doesn't answer, the text may have been sent, so it counts as paid for and isn't repeated.

### Signing in by phone

- The Manage page takes an email address or a phone number. A number gets a code of 6 digits by text, which works once and for 15 minutes (`AUTH_TOKEN_EXPIRY_MINUTES`). Only a keyed hash of it is stored.
- A code is only sent to a number that is on a stored watch, now or earlier. The page says "If this number has watches, we've sent it a code" either way, and also when the number has had its codes for the day. The log has the reason, like `Code not sent to ***23: DAILY_LIMIT.`
- Codes can be tried 5 times per number in 15 minutes, and 10 times per IP address in an hour. An IP address can ask for 5 codes an hour, by text and email together. These limits are in the code, not settings.
- Someone who signed in by phone sees the watches with that number. They can cancel those without an email address. From the others they can only remove the number: those go on by email, and the address isn't shown.
- While texts are paused or off, or the codes for everyone are used up, the page asks only for an email address. People who are signed in by phone already stay signed in.
- If Twilio answers that the number replied STOP or can't get texts, it is removed from its watches, as with an alert.

### What limits the spending

- Alerts and sign-in codes are paid from the same budget, but the other limits are counted for each of them alone.
- Each text is counted in the SQLite database before it is sent, so a restart or several threads can't go over the budget.
- The real balance is read every 30 minutes. Texts sent since then are subtracted from it. If it can't be read for a day, or not at all after a start, texts pause.
- When either limit is reached, texts stop and the popup doesn't offer them any more. Emails continue.
- A reply of STOP removes the number from all its watches, and so does a landline or invalid number, two texts in a row that didn't arrive, or the limit per number. Watches with an email address go on by email, and the others end. The result of a text is looked up before the next one to the same number, so no webhook is needed.
- One IP address can add a phone number to 100 watches a day. This limit is in the code, not a setting.
- If Twilio refuses the login or the account, texts pause for 15 minutes before the next try.

A text costs [$0.0083 plus a carrier fee of $0.0064 to $0.0087](https://www.twilio.com/en-us/sms/pricing/ca), so at most $0.017. The default of $0.02 leaves some room, and a budget of $12 gives 600 texts. Two costs aren't in the budget, but the balance check covers them: the number's rent of $1.15 a month, and $0.0083 for each text someone sends to your number.

If you add credit later, raise `SMS_BUDGET_DOLLARS` too. It is a total, not a monthly amount.

## Setting up Twilio

1. **Turn off auto-recharge**, so that nothing can be charged beyond your credit. Open **Billing** in the [Twilio Console](https://console.twilio.com/), then the billing group's **Settings** > **Auto-recharge**, and select **Cancel auto-recharge**. In the older layout it is **Billing Overview** > **Edit auto recharge settings**. See [how to cancel auto-recharge](https://help.twilio.com/articles/55716606268699-How-do-I-change-or-cancel-auto-recharge). Without it, Twilio [suspends the account](https://help.twilio.com/articles/223183248) when the balance is used up. The `SMS_MIN_BALANCE_DOLLARS` setting stops texts before that.
2. **Check that the account is upgraded.** A [trial account](https://www.twilio.com/docs/usage/trials) can only text up to 5 numbers that you have verified, can't send its own wording, and expires after 30 days.
3. **Check your primary compliance profile.** Without an approved one, an upgraded account can also [only text verified numbers](https://www.twilio.com/docs/api/errors/21608). Open **Trust Hub** > **Profiles** and, if it isn't approved, complete the [individual or business profile](https://www.twilio.com/docs/trust-hub/profiles/primary-compliance-profiles).
4. **Get a number**, if you don't have one: [**Phone Numbers** > **Buy a number**](https://console.twilio.com/us1/develop/phone-numbers/manage/search), country Canada, type Local, with the SMS capability. It costs $1.15 a month. The Console says so if it needs an address first. Copy the number into `TWILIO_FROM_NUMBER`. It doesn't need a webhook or a messaging service.
5. **Allow only Canada** under [**Messaging** > **Settings** > **Geo permissions**](https://console.twilio.com/us1/develop/sms/settings/geo-permissions). The backend only accepts Canadian area codes, so this is a second lock. See [SMS geo permissions](https://www.twilio.com/docs/messaging/guides/sms-geo-permissions).
6. **Copy the Account SID** from the Console's home page into `TWILIO_ACCOUNT_SID`.
7. **Create an API key** under [API keys & tokens](https://www.twilio.com/console/project/api-keys), in the United States (US1) region, with the type **Standard**. Copy the SID and the secret. A Standard key can send texts, look them up and read the balance, but it can't manage the account or create keys, unlike the main auth token. A Restricted key doesn't work, because [its permissions](https://www.twilio.com/docs/iam/api-keys/restricted-api-keys) don't include reading the balance.

### Registration

A Canadian local number that only texts Canadian numbers doesn't need A2P 10DLC registration. That applies to [texts to US numbers](https://www.twilio.com/docs/api/errors/30034), which this backend never sends. Toll-free numbers need a [verification](https://www.twilio.com/en-us/guidelines/ca/sms) first, and aren't accepted in `TWILIO_FROM_NUMBER`.

Canadian carriers filter texts from programs strictly, and Twilio recommends short codes or verified toll-free numbers for them, so some texts may not arrive. That is another reason to enter an email address too.

### STOP, START and HELP

Twilio [answers these itself](https://help.twilio.com/articles/223134027-Twilio-support-for-opt-out-keywords-SMS-STOP-filtering-) for local numbers, with nothing to set up. After STOP it refuses further texts with [error 21610](https://www.twilio.com/docs/api/errors/21610), for which it doesn't charge, and the backend removes that number from its watches. To get texts again, the person replies START and enters the number in a new watch.

## Testing it

1. Restart the backend. The log should say `Text alerts are on.`, and then the Twilio balance.
2. Watch a full section that is likely to open, with your own number in the popup.
3. When the alert comes, the log shows `Text to ***23 for requests [12]: ACCEPTED.` with the last two digits of your number.
4. Check the text under **Monitor** > **Logs** > **Messaging** in the Console. It should be `Delivered` and one segment.

If something is refused, the log has Twilio's [error code](https://www.twilio.com/docs/api/errors). The usual ones are 20003 (wrong key or Account SID), 21608 (trial account or no approved profile), 21408 (Canada is turned off in geo permissions) and 21606 (the number can't send texts).

## Turning it off

Remove the `TWILIO_` values and restart. Watches with an email address go on by email. Those with only a number stay pending, in case you turn texts on again. To end them and delete all numbers:

```sh
sqlite3 data/course_watches.db "UPDATE watch_requests SET status = 'cancelled' WHERE status = 'pending_text'; UPDATE watch_requests SET phone = NULL, phone_agreed_at = NULL;"
```

Release the number in the Console to stop its rent. Twilio keeps its own log of the texts it sent, including the numbers.
