"""``python -m app`` のモジュールエントリポイント。"""

if __name__ == "__main__":
    # 読み込みの途中に停止操作が届いても、traceback を出さずに終わる。
    try:
        from app.cli import run
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    run()
