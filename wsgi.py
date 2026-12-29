from app import create_app, demo

app = create_app()

# The sales demo loads its fictional pub on every start. Nothing in live.
demo.boot()

if __name__ == "__main__":
    from waitress import serve

    serve(app, host="0.0.0.0", port=5053)
