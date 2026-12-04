import sys

from tvwin.sslutil import configure_system_trust

# Antes de cualquier HTTPS: confiar en CAs de Windows (antivirus / proxy).
configure_system_trust()

if __name__ == "__main__":
    # Host DRM Mediaset (proceso STA embebido vía SetParent).
    if len(sys.argv) >= 3 and sys.argv[1] == "--mediaset-drm":
        from tvwin.mediaset_drm import main as drm_main

        raise SystemExit(drm_main(["--host", sys.argv[2]]))

    from tvwin.app import main

    main()
