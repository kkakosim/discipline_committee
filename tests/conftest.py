"""Run the tests with the code's defaults: ignore a local .env (password, models, weights) and clear its values
from the environment."""
import os

os.environ["MATCHER_IGNORE_DOTENV"] = "1"
for _k in [k for k in os.environ if k == "ADMIN_PASSWORD" or k.startswith(("MODEL_", "WEIGHT_", "REVIEW_", "SCREEN_", "COLOR_"))]:
    os.environ.pop(_k)
