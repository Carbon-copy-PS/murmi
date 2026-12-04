import os

# Tests assume email verification is required, whatever the developer's .env says.
# Set before the app's load_dotenv() runs (it never overrides an existing variable);
# tests of the switch patch it themselves.
os.environ["EMAIL_VERIFICATION_REQUIRED"] = ""
