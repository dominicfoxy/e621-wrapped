# e621 Wrapped

Generate a static, mobile-first "Wrapped" style recap from an e621 user's favorites.

The script is designed to be conse--

## Shut up and tell me how to run this

```bash
export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by your_e621_username'

python3 e621_wrapped.py \
  --login some_public_username \
  --output-dir tmp/e621-wrapped-some_public_username
```

Open the generated `index.html` in a browser.

## Back to the notes

I wrote this as a joke. Then I decided to make it real. Ish. It tells you what you like, based on your e621 faves.

Look, don't expect it to actually be as good as Spooify Wrapped. This is a dumb script, no AI calls anywhere.

The script is designed to be conservative with privacy and e621 infrastructure:

- public favorites work without authentication
- you can authenticate to allow the script to see anything your user account can see
- API keys are never accepted as command-line arguments to save idiots from themselves
- raw post payloads are not written unless `--save-posts` is passed
- selected media is cached locally instead of hotlinked
- all e621 API and media requests are rate-limited
- generated images link to the original e621 post pages

## Requirements

- Python 3.11+
- No third-party Python packages
- An e621-compliant User-Agent

## Authenticated Mode

Use this only when the target favorites require your account to access them.
Do not pass API keys as command-line arguments; use an env var, stdin, or the hidden prompt.

```bash
export ART_ARCHIVE_USER_AGENT='e621-wrapped/0.1 by your_e621_username'
export E621_API_KEY='your-api-key'

python3 e621_wrapped.py \
  --user-id your_user_id \
  --auth-login your_e621_username \
  --api-key-env E621_API_KEY \
  --output-dir tmp/e621-wrapped-private
```

## Outputs

- `index.html` - static slide deck
- `e621-wrapped.json` - summary data used by the deck
- `media/` - cached selected hero/representative images
- `posts.json` - optional raw payload, only when `--save-posts` is used

## Safety Notes

This is an unofficial fan/tooling project. It is not owned by, operated by, endorsed by, or affiliated with e621, e926, or their staff.

The generated deck can reveal sensitive taste/profile information. Share the Python script so others can generate their own deck; do not share someone else's output folder or raw `posts.json` unless they explicitly want that. Consent is sexy.

This project enforces a fixed request delay and HTTP 429 backoff. There is intentionally no option to disable rate limiting or hotlink media.

E621 is an adult website. There are adult things there. Don't use this tool if it is illegal for you to look at naked animal people.

## License

PolyForm Noncommercial License 1.0.0. See [LICENSE](LICENSE).
