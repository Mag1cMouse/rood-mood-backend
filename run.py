from dotenv import load_dotenv

load_dotenv()

from app import create_app
from app.extensions import socketio

app = create_app()


if __name__ == "__main__":
    app.config["DEBUG"] = app.config.get("ENVIRONMENT") == "development"
    socketio.run(app, host="0.0.0.0", port=app.config.get("PORT", 5000), debug=app.config["DEBUG"])
