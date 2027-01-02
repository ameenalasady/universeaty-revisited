# Email setup

Universeaty sends two kinds of email: seat alerts and access codes. By default both go through the Gmail account in `EMAIL_SENDER` and `PASSWORD`. You can add one or two SMTP providers, so that emails come from your own domain, and keep Gmail as the backup. Every email tries them in this order:

1. The primary provider, for example [Resend](https://resend.com)'s free plan: 100 emails a day, 3,000 a month, and no open or click tracking unless you turn it on.
2. The secondary provider, for example [Amazon SES](https://aws.amazon.com/ses/), which costs a little but can send more.
3. Gmail.

Both providers are optional. Any provider with SMTP over TLS works.

## Settings

Set these in `backend/.env` and restart the backend. The first four are required together.

| Variable | Resend value | Meaning |
| --- | --- | --- |
| `PRIMARY_SMTP_HOST` | `smtp.resend.com` | SMTP server |
| `PRIMARY_SMTP_USERNAME` | `resend` | Always this word |
| `PRIMARY_SMTP_PASSWORD` | the API key | Starts with `re_` |
| `PRIMARY_SMTP_SENDER` | `alerts@universeaty.ca` | From address, without a display name |
| `PRIMARY_SMTP_PORT` | `587` (default) or `465` | 465 uses TLS from the start, any other port must offer STARTTLS |
| `PRIMARY_SMTP_DAILY_LIMIT` | `100` (default) | Most emails to send through it per day, in UTC |
| `PRIMARY_SMTP_AUTH_RESERVE` | `20` (default) | Part of the limit that only access codes may use |

The secondary provider has the same settings with the same meaning and defaults:

| Variable | Amazon SES value |
| --- | --- |
| `SECONDARY_SMTP_HOST` | `email-smtp.<region>.amazonaws.com`, such as `email-smtp.us-east-1.amazonaws.com` |
| `SECONDARY_SMTP_USERNAME` | the SMTP username |
| `SECONDARY_SMTP_PASSWORD` | the SMTP password, which is not the secret access key |
| `SECONDARY_SMTP_SENDER` | `alerts@universeaty.ca` |
| `SECONDARY_SMTP_PORT` | `587` (default) or `465` |
| `SECONDARY_SMTP_DAILY_LIMIT` | what you want to pay for at most, `100` by default |
| `SECONDARY_SMTP_AUTH_RESERVE` | `20` (default) |

`EMAIL_REPLY_TO` is optional. It sets the Reply-To address on all emails, including those sent through Gmail.

- **Set `PRIMARY_SMTP_AUTH_RESERVE=0` when you add a secondary provider.** The reserve keeps some emails free for access codes. With a secondary provider, codes have somewhere else to go, so alerts can use all of the free emails.
- **A mistake only turns off that provider.** If a setting is missing or invalid, the backend logs a warning at startup and uses the others.
- **Only the secondary is set:** it is used first, then Gmail.
- **Both have the same host:** only the primary is used, and the backend logs a warning. Emails are counted by host, so two accounts at one provider would share a count.

Keep `EMAIL_SENDER` and `PASSWORD` set. The backup needs them, and the API turns off new watches without them.

## How it works

- Seat alerts use a provider until only its reserve is left (80 emails with the defaults), and access codes until the full limit. After that, emails go to the next provider until midnight UTC.
- Each provider's count is kept in the SQLite database, so a restart doesn't reset it. It only knows about emails sent by this backend.
- If a provider says that its daily or monthly quota is used up, emails go to the next one and it is tried again after 15 minutes. This also covers Resend's monthly limit, which isn't counted here.
- If a provider can't be reached, or refuses the login, sender or message, or says that emails come too fast, the same email goes to the next one straight away. Only a reply that is clearly about the recipient's address counts as a bad recipient, which ends the watch.
- If the connection drops after the message was handed over but before the provider confirmed it, the email is also sent through the next one. It may then arrive twice, which is better than a lost alert.
- After repeated failures a provider is paused for a few minutes (`SMTP_CIRCUIT_FAILURE_THRESHOLD`, `SMTP_CIRCUIT_COOLDOWN_SECONDS`). The others keep working.
- If Gmail's own sending limit is reached and nothing else can send, watches stay active and Gmail is tried again every 15 minutes. If all providers are at their limits, the website shows a notice. It goes away when one of them accepts an email or has room for alerts again, and it survives a restart.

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

## Setting up Amazon SES

SES is the secondary provider here. Pick one region, such as `us-east-1`, and use it for everything below. DNS records in Cloudflare must be set to **DNS only**.

1. **Verify the domain.** In the SES console, create an identity for the domain `universeaty.ca` with Easy DKIM. Add the three `CNAME` records it shows, like `<token>._domainkey` pointing to `<token>.dkim.amazonses.com`. They don't conflict with Resend's DKIM record.
2. **Set a custom MAIL FROM domain** on the identity, so that SPF passes for your own domain. Use a subdomain that nothing else uses, such as `bounce.universeaty.ca`. Resend already uses `send`. Add the two records that SES shows:

   | Type | Name | Content | Other |
   | --- | --- | --- | --- |
   | `MX` | `bounce` | `feedback-smtp.<region>.amazonses.com` | Priority `10`, and the only `MX` record there |
   | `TXT` | `bounce` | `v=spf1 include:amazonses.com ~all` | |

3. **Request production access** in the SES console. Until Amazon approves it, SES only sends to addresses you verified. It refuses all others with `Email address is not verified`, and the backend then uses Gmail.
4. **Create a send-only IAM user.** **Create SMTP credentials** in the SES console makes the user and shows its SMTP username and password once. Then edit the user's policy so that it can only send from your address:

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": "ses:SendRawEmail",
         "Resource": "*",
         "Condition": {
           "StringEquals": { "ses:FromAddress": "alerts@universeaty.ca" }
         }
       }
     ]
   }
   ```

   The SMTP password is calculated from the user's secret access key for one region. It doesn't work in another region, and the secret access key itself doesn't work as the password.
5. **Set the variables** in `backend/.env`, set `PRIMARY_SMTP_AUTH_RESERVE=0`, and restart the backend. The log should name both providers in `Sending emails through smtp.resend.com as ..., then through email-smtp.<region>.amazonaws.com as ...`.

**Cost:** SES charges about $0.10 to $0.16 for 1,000 emails. `SECONDARY_SMTP_DAILY_LIMIT` is the most this backend sends through it per day, so it caps the cost. A limit of 500 is at most about $0.08 a day. SES also has its own limits per second and per 24 hours. Keep ours below its daily one.

Sources, all from Amazon's documentation: [MAIL FROM](https://docs.aws.amazon.com/ses/latest/dg/mail-from.html), [SMTP credentials](https://docs.aws.amazon.com/ses/latest/dg/smtp-credentials.html), [permissions](https://docs.aws.amazon.com/ses/latest/dg/control-user-access.html), [SMTP errors](https://docs.aws.amazon.com/ses/latest/dg/troubleshoot-smtp.html).

## Good to know about Resend

- **Received emails count** towards the daily and monthly quota, so leave receiving off.
- **Suppressed addresses:** when an email bounces for good or someone marks it as spam, Resend skips later emails to that address. This backend may still count them as sent. Check the [suppression list](https://resend.com/emails/suppressions) if a student says nothing arrives.
- **Bounce and spam rates** must stay under 4% and 0.08%. Resend can pause an account above that. Emails then go to the next provider.
- **Storage:** Resend keeps the content of sent emails for 30 days.

Sources, all from Resend's documentation: [SMTP](https://resend.com/docs/send-with-smtp), [adding a domain](https://resend.com/docs/add-a-domain), [Cloudflare](https://resend.com/docs/guides/dns/cloudflare), [return path](https://resend.com/docs/dashboard/domains/custom-return-path), [subdomains](https://resend.com/docs/dashboard/domains/introduction), [DMARC](https://resend.com/docs/dashboard/domains/dmarc), [API keys](https://resend.com/docs/create-an-api-key), [quotas and limits](https://resend.com/docs/knowledge-base/account-quotas-and-limits), [tracking](https://resend.com/docs/dashboard/domains/tracking), [suppressions](https://resend.com/docs/dashboard/emails/email-suppressions).
