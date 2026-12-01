from headshots.web import create_app

app = create_app()

if __name__ == "__main__":  # development: python wsgi.py
    import os
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8080")), threaded=True)
