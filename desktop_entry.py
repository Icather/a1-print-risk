import sys

if __name__ == "__main__":
    if "--record" in sys.argv:
        sys.argv.remove("--record")
        from a1risk.acceptance import main
    else:
        from a1risk.dashboard import main
    main()
