from tvwin.sslutil import configure_system_trust

# Antes de cualquier HTTPS: confiar en CAs de Windows (antivirus / proxy).
configure_system_trust()

from tvwin.app import main

if __name__ == "__main__":
    main()
