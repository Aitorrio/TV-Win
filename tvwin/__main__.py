from tvwin.sslutil import configure_system_trust

configure_system_trust()

from .app import main

if __name__ == "__main__":
    main()
