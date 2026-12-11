import os

from dotenv import load_dotenv

load_dotenv()

from backend import create_app

app = create_app()

if __name__ == '__main__':
    PORT = int(os.getenv('PORT', 5000))
    app.run(host='127.0.0.1', port=PORT, debug=False)
