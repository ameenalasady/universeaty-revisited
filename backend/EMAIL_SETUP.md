# Email setup

Universeaty sends two kinds of email: seat alerts and access codes. By default both go through the Gmail account in `EMAIL_SENDER` and `PASSWORD`. You can add a primary SMTP provider, so that emails come from your own domain, and keep Gmail as the backup. Without the settings below nothing changes.

The steps use [Brevo](https://www.brevo.com)'s free plan (300 emails a day) as the example. Any provider with SMTP over TLS works.

## Settings

Set these in `backend/.env`. The first four are required together. If some are missing or a value is invalid, the backend logs a warning at startup and sends everything through Gmail.

| Variable | Brevo value | Meaning |
| --- | --- | --- |
| `PRIMARY_SMTP_HOST` | `smtp-relay.brevo.com` | SMTP server |
| `PRIMARY_SMTP_USERNAME` | the SMTP login, often `...@smtp-brevo.com` | Login, not the sender address |
| `PRIMARY_SMTP_PASSWORD` | the SMTP key | Not an API key |
| `PRIMARY_SMTP_SENDER` | `alerts@universeaty.ca` | From address, without a display name |
| `PRIMARY_SMTP_PORT` | `587` (default) or `465` | 465 uses TLS from the start, any other port must offer STARTTLS |
| `PRIMARY_SMTP_DAILY_LIMIT` | `300` (default) | Most emails to send through it in any 24 hours |
| `PRIMARY_SMTP_AUTH_RESERVE` | `30` (default) | Part of the limit that only access codes may use |
| `EMAIL_REPLY_TO` | optional | Reply-To address on all emails, including those sent through Gmail |

Keep `EMAIL_SENDER` and `PASSWORD` set. The backup needs them, and the API turns off new watches without them.

## How it works

- Seat alerts use the primary provider until only the reserve is left (270 emails with the defaults), and access codes until the full limit. After that, emails go through Gmail.
- The limit covers a rolling 24 hours rather than a calendar day, because Brevo doesn't say when its day starts. The count is kept in the SQLite database, so a restart doesn't reset it. It only knows about emails sent by this backend, so lower the limit if you also send from the same Brevo account in other ways.
- If the primary provider can't be reached, or refuses the login, sender, quota or message, the same email goes through Gmail straight away. Only a reply that is clearly about the recipient's address counts as a bad recipient, which ends the watch.
- If the connection drops after the message was handed over but before the provider confirmed it, the email is also sent through Gmail. It may then arrive twice, which is better than a lost alert.
- After repeated failures a provider is paused for a few minutes (`SMTP_CIRCUIT_FAILURE_THRESHOLD`, `SMTP_CIRCUIT_COOLDOWN_SECONDS`). The other one keeps working.

## Setting up Brevo

1. **Create a free account** at [brevo.com](https://www.brevo.com) and complete the profile. Brevo has to approve an account before it can send.
2. **Authenticate the domain.** Open Settings > Senders, Domains, IPs > Domains and add your domain. Brevo then either signs in to Cloudflare and adds the DNS records for you, or shows them to copy. To add them yourself, open the domain in Cloudflare, go to DNS > Records, and create each record exactly as shown:
   - **Brevo code** (TXT): proves that you own the domain.
   - **DKIM** (two CNAME records, or one TXT): signs the emails. Set CNAME records to "DNS only" (proxy off), and turn off CNAME flattening for them.
   - **DMARC** (TXT at `_dmarc`): start with `v=DMARC1; p=none; rua=mailto:rua@dmarc.brevo.com`. A domain must have only one DMARC record, so edit the existing one if there is one.
   - **SPF**: nothing to add. The free plan uses Brevo's shared servers, where SPF passes through Brevo's own domain, and DMARC passes through DKIM. Leave any SPF record you already have as it is.

   Then select the option to authenticate the domain. DNS changes can take up to 48 hours.
3. **Add the sender** `alerts@<your domain>` under Senders on the same page. Do this after authenticating the domain, so that it is verified automatically. Nothing needs to receive mail at that address, but replies to it are lost unless you set one up or use `EMAIL_REPLY_TO`.
4. **Create an SMTP key** under Settings > SMTP & API > SMTP. Use the standard type with no expiry date. Brevo shows the key only once. The SMTP login is on the same page. Brevo turns off keys that haven't sent anything for 90 days.
5. **Check authorized IPs.** If blocking of unknown IP addresses is on for SMTP keys (Settings > Security > Authorized IPs), add the server's public IP address. Otherwise Brevo answers with error 525 and everything goes through Gmail.
6. **Set the variables** in `backend/.env` and restart the backend.
7. **Check it.** The log should say `Sending emails through smtp-relay.brevo.com as ...` at startup. Request an access code for a Gmail address: the log line for it should end in `via smtp-relay.brevo.com`. In Gmail, open the email, choose ⋮ > "Show original", and check that SPF, DKIM and DMARC all say PASS and that DKIM names your own domain.

After a few weeks without problems you can move DMARC from `p=none` to `p=quarantine`. Any other service that sends from your domain must pass DMARC by then too. The Gmail backup isn't affected, since its emails come from the Gmail address.

## Good to know about Brevo's free plan

- **Over the limit:** Brevo doesn't refuse extra transactional emails. It holds up to 1,000 of them in a queue and drops the rest, so an alert could arrive hours late without an error. That is why the limit is counted here.
- **Tracking:** Brevo adds an open-tracking pixel and rewrites links to count clicks, including the sign-in link in access code emails. Turning this off completely is reserved for Enterprise customers. Other plans can make it anonymous under Settings > Automations > Transactional emails > Tracking.
- **Branding:** Brevo says its logo always appears in the footer of emails from the free plan. It doesn't say whether that includes transactional emails sent over SMTP, so look at the first test email.
- **Blocked addresses:** Brevo finds out that an address doesn't exist only after accepting the email. It then blocks that address and silently drops later emails to it, while this backend counts them as sent. Check Settings > Transactional emails > Blocked or Unsubscribed contacts if a student says nothing arrives.

Sources: [SMTP settings](https://help.brevo.com/hc/en-us/articles/7924908994450-Send-transactional-emails-using-Brevo-SMTP), [SMTP keys](https://help.brevo.com/hc/en-us/articles/7959631848850-Create-and-manage-your-SMTP-keys), [SMTP errors](https://help.brevo.com/hc/en-us/articles/115000188150-Troubleshooting-Issues-with-Brevo-SMTP), [domain authentication](https://help.brevo.com/hc/en-us/articles/12163873383186-Authenticate-your-domain-with-Brevo-Brevo-code-DKIM-DMARC), [domain setup](https://help.brevo.com/hc/en-us/articles/35337929909778-Set-up-your-domain-in-Brevo), [free plan limits](https://help.brevo.com/hc/en-us/articles/208580669-FAQs-What-are-the-limits-of-the-Free-plan), [blocked contacts](https://help.brevo.com/hc/en-us/articles/5311015528594-View-your-blocklisted-contacts-unsubscriptions-complaints-hard-bounces), [senders](https://help.brevo.com/hc/en-us/articles/208836149-Create-a-new-sender-From-name-and-From-email), [logo](https://help.brevo.com/hc/en-us/articles/209429285-Will-my-contacts-know-that-I-m-using-Brevo), [anonymous tracking](https://help.brevo.com/hc/en-us/articles/11643306229906-Can-I-anonymize-the-tracking-of-opens-and-clicks-for-my-emails), [turning tracking off](https://community.brevo.com/t/no-way-to-disable-by-option-tracking-in-transactional-e-mail/201/28).
