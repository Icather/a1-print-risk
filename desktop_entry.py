import sys

if __name__ == "__main__":
    if "--record" in sys.argv:
        sys.argv.remove("--record")
        from a1risk.acceptance import main
    elif "--no-browser" in sys.argv or "--browser" in sys.argv:
        if "--browser" in sys.argv:
            sys.argv.remove("--browser")
        from a1risk.dashboard import main
    else:
        from a1risk.portable import main
    main()
