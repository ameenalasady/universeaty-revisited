# Email setup

Universeaty sends two kinds of email: seat alerts and access codes. By default both go through the Gmail account in `EMAIL_SENDER` and `PASSWORD`. You can add a primary SMTP provider, so that emails come from your own domain, and keep Gmail as the backup.

The steps use [Resend](https://resend.com)'s free plan as the example: 100 emails a day, 3,000 a month, and no open or click tracking unless you turn it on. Any provider with SMTP over TLS works.

## Settings

Set these in `backend/.env`. The first four are required together. If some are missing or a value is invalid, the backend logs a warning at startup and sends everything through Gmail.

| Variable | Resend value | Meaning |
| --- | --- | --- |
| `PRIMARY_SMTP_HOST` | `smtp.resend.com` | SMTP server |
| `PRIMARY_SMTP_USERNAME` | `resend` | Always this word |
| `PRIMARY_SMTP_PASSWORD` | the API key | Starts with `re_` |
| `PRIMARY_SMTP_SENDER` | `alerts@universeaty.ca` | From address, without a display name |
| `PRIMARY_SMTP_PORT` | `587` (default) or `465` | 465 uses TLS from the start, any other port must offer STARTTLS |
| `PRIMARY_SMTP_DAILY_LIMIT` | `100` (default) | Most emails to send through it per day, in UTC |
| `PRIMARY_SMTP_AUTH_RESERVE` | `20` (default) | Part of the limit that only access codes may use |
| `EMAIL_REPLY_TO` | optional | Reply-To address on all emails, including those sent through Gmail |

Keep `EMAIL_SENDER` and `PASSWORD` set. The backup needs them, and the API turns off new watches without them.

## How it works

- Seat alerts use the primary provider until only the reserve is left (80 emails with the defaults), and access codes until the full limit. After that, emails go through Gmail until midnight UTC.
- The count is kept in the SQLite database, so a restart doesn't reset it. It only knows about emails sent by this backend.
- If the provider says that its daily or monthly quota is used up, emails go through Gmail and the provider is tried again after 15 minutes. This also covers Resend's monthly limit, which isn't counted here.
- If the provider can't be reached, or refuses the login, sender or message, the same email goes through Gmail straight away. Only a reply that is clearly about the recipient's address counts as a bad recipient, which ends the watch.
- If the connection drops after the message was handed over but before the provider confirmed it, the email is also sent through Gmail. It may then arrive twice, which is better than a lost alert.
- After repeated failures a provider is paused for a few minutes (`SMTP_CIRCUIT_FAILURE_THRESHOLD`, `SMTP_CIRCUIT_COOLDOWN_SECONDS`). The other one keeps working.
- If Gmail's own sending limit is reached and nothing else can send, watches stay active and Gmail is tried again every 15 minutes. Meanwhile the website shows a notice. It goes away when Gmail accepts an email or the primary provider has room for alerts again, and it survives a restart.

## Setting up Resend

1. **Create an account** at [resend.com/signup](https://resend.com/signup). Free accounts can send right away, without an approval step.
2. **Add the domain.** On the [Domains page](https://resend.com/domains), select **Add Domain**, enter `universeaty.ca`, and pick the region closest to your users (`us-east-1` for Ontario). See [Root domain or subdomain](#root-domain-or-subdomain) below. Leave receiving and tracking off.
3. **Add the DNS records.** The quickest way is **Sign in to Cloudflare** on the domain's page in Resend, which adds them for you. To do it by hand, open the domain in Cloudflare, go to the DNS records, and copy each record from the **Records** tab in Resend. The names are relative to your domain, so enter `send`, not `send.universeaty.ca`.

   | Type | Name | Content | Other |
   | --- | --- | --- | --- |
   | `TXT` | `resend._domainkey` | the DKIM key, starting with `p=` | |
   | `MX` | `send` | like `feedback-smtp.us-east-1.amazonses.com` | Priority `10` |
   | `TXT` | `send` | like `v=spf1 include:amazonses.com ~all` | |

   Newer domains may show two `CNAME` records, for `send` and `rsend`, instead of the last two. Add both and set their proxy status to **DNS only**. What Resend shows always wins over this table. None of these records change your domain's existing email.
4. **Verify.** Select **Verify DNS Records** in Resend. It often takes about 15 minutes, and at most 72 hours.
5. **Add a DMARC record** in Cloudflare, unless the domain already has one: type `TXT`, name `_dmarc`, content `v=DMARC1; p=none;`. To get reports, add `rua=mailto:` and an address that can receive email, preferably at the same domain.
6. **Create an API key** on the [API Keys page](https://resend.com/api-keys). Choose **Sending access** and restrict it to your domain. Resend shows the key only once.
7. **Set the variables** in `backend/.env` and restart the backend. The log should say `Sending emails through smtp.resend.com as ...`.
8. **Check it.** Request an access code for a Gmail address. The log line for it should end in `via smtp.resend.com`. In Gmail, open the email, choose ⋮ > **Show original**, and check that SPF, DKIM and DMARC all say PASS and that DKIM names your domain.

After a few weeks of DMARC passing for everything your domain sends, change `p=none` to `p=quarantine`. The Gmail backup isn't affected, since its emails come from the Gmail address.

### Root domain or subdomain

Resend recommends sending from a subdomain, such as `alerts@mail.universeaty.ca`, so that different kinds of email don't share a reputation. Universeaty only sends emails that people asked for, so there is nothing to separate, and `alerts@universeaty.ca` is easier to recognise. We use the root domain. If you also send newsletters or personal email from your domain, use a subdomain. You then have to add that subdomain in Resend, and `PRIMARY_SMTP_SENDER` must be an address on it.

## Good to know about Resend

- **Received emails count** towards the daily and monthly quota, so leave receiving off.
- **Suppressed addresses:** when an email bounces for good or someone marks it as spam, Resend skips later emails to that address. This backend may still count them as sent. Check the [suppression list](https://resend.com/emails/suppressions) if a student says nothing arrives.
- **Bounce and spam rates** must stay under 4% and 0.08%. Resend can pause an account above that. Emails then go through Gmail.
- **Storage:** Resend keeps the content of sent emails for 30 days.

Sources, all from Resend's documentation: [SMTP](https://resend.com/docs/send-with-smtp), [adding a domain](https://resend.com/docs/add-a-domain), [Cloudflare](https://resend.com/docs/guides/dns/cloudflare), [return path](https://resend.com/docs/dashboard/domains/custom-return-path), [subdomains](https://resend.com/docs/dashboard/domains/introduction), [DMARC](https://resend.com/docs/dashboard/domains/dmarc), [API keys](https://resend.com/docs/create-an-api-key), [quotas and limits](https://resend.com/docs/knowledge-base/account-quotas-and-limits), [tracking](https://resend.com/docs/dashboard/domains/tracking), [suppressions](https://resend.com/docs/dashboard/emails/email-suppressions).
