"""A fake store-launcher prefix for the launcher import tests: system.reg
entries the way Rockstar, Ubisoft Connect and GOG Galaxy write them, the C:
drive link, and small stand-in exes (sizes matter: the biggest exe wins)."""
import os
from pathlib import Path

ROCKSTAR_EXE = "drive_c/Program Files/Rockstar Games/Launcher/Launcher.exe"
UBISOFT_EXE = "drive_c/Program Files (x86)/Ubisoft/Ubisoft Game Launcher/upc.exe"


def make_launcher_prefix(pfx) -> Path:
    pfx = Path(pfx)
    dc = pfx / "drive_c"

    def exe(rel, size):
        p = dc / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"MZ" + b"\0" * size)

    exe("Program Files/Rockstar Games/Launcher/Launcher.exe", 5000)
    exe("Program Files/Rockstar Games/Red Dead Redemption 2/RDR2.exe", 90000)
    exe("Program Files/Rockstar Games/Red Dead Redemption 2/uninstall.exe", 3000)
    exe("Program Files/Rockstar Games/Grand Theft Auto V/GTA5.exe", 90000)
    exe("Program Files/Rockstar Games/Grand Theft Auto V/PlayGTAV.exe", 900)
    exe("Program Files/Rockstar Games/Social Club/SocialClubHelper.exe", 9000)
    exe("Program Files (x86)/Ubisoft/Ubisoft Game Launcher/upc.exe", 5000)
    exe("Program Files (x86)/Ubisoft/Ubisoft Game Launcher/games/Far Cry 5/bin/FarCry5.exe", 80000)
    exe("Program Files (x86)/Ubisoft/Ubisoft Game Launcher/games/Far Cry 5/bin/CrashReporter.exe",
        99000)
    exe("Program Files (x86)/Ubisoft/Ubisoft Game Launcher/games/Assassin's Creed Origins/"
        "ACOrigins.exe", 70000)
    exe("GOG Games/Witcher 3/bin/x64/witcher3.exe", 60000)
    exe("GOG Games/Witcher 3/unins000.exe", 1000)
    exe("Program Files (x86)/Common Files/Thing/vcredist_x64.exe", 1000)
    (pfx / "dosdevices").mkdir(exist_ok=True)
    os.symlink("../drive_c", pfx / "dosdevices" / "c:")
    reg = r'''WINE REGISTRY Version 2
    ;; All keys relative to \\Machine
    
    [Software\\Wow6432Node\\Rockstar Games\\Launcher] 1700000000
    "InstallFolder"="C:\\Program Files\\Rockstar Games\\Launcher"
    
    [Software\\Wow6432Node\\Rockstar Games\\Red Dead Redemption 2] 1700000000
    #time=1d
    "InstallFolder"="C:\\Program Files\\Rockstar Games\\Red Dead Redemption 2"
    
    [Software\\Wow6432Node\\Rockstar Games\\Grand Theft Auto V] 1700000000
    "InstallFolder"="C:\\Program Files\\Rockstar Games\\Grand Theft Auto V"
    
    [Software\\Wow6432Node\\Ubisoft\\Launcher\\Installs\\5595] 1700000000
    "InstallDir"="C:/Program Files (x86)/Ubisoft/Ubisoft Game Launcher/games/Far Cry 5/"
    
    [Software\\Wow6432Node\\Ubisoft\\Launcher\\Installs\\3539] 1700000000
    "InstallDir"="C:/Program Files (x86)/Ubisoft/Ubisoft Game Launcher/games/Assassin's Creed Origins/"
    
    [Software\\Wow6432Node\\GOG.com\\Games\\1207664663] 1700000000
    "exe"="C:\\GOG Games\\Witcher 3\\bin\\x64\\witcher3.exe"
    "gameName"="The Witcher 3: Wild Hunt"
    "path"="C:\\GOG Games\\Witcher 3"
    
    [Software\\Wow6432Node\\GOG.com\\Games\\1640424747] 1700000000
    "dependsOn"="1207664663"
    "gameName"="Witcher 3 DLC"
    "path"="C:\\GOG Games\\Witcher 3"
    
    [Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Uplay Install 5595] 1700000000
    "DisplayName"="Far Cry 5"
    "InstallLocation"="C:\\Program Files (x86)\\Ubisoft\\Ubisoft Game Launcher\\games\\Far Cry 5"
    
    [Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Uplay Install 3539] 1700000000
    "DisplayName"="Assassin's Creed Origins"
    
    [Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Uplay] 1700000000
    "DisplayName"="Ubisoft Connect"
    "InstallLocation"="C:\\Program Files (x86)\\Ubisoft\\Ubisoft Game Launcher"
    
    [Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\Rockstar Games Social Club] 1700000000
    "DisplayName"="Rockstar Games Social Club"
    "InstallLocation"="C:\\Program Files\\Rockstar Games\\Social Club"
    
    [Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\VC] 1700000000
    "DisplayName"="Microsoft Visual C++ 2019 Redistributable"
    "InstallLocation"="C:\\Program Files (x86)\\Common Files\\Thing"
    
    [Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\{RDR2}] 1700000000
    "DisplayIcon"="C:\\Program Files\\Rockstar Games\\Red Dead Redemption 2\\RDR2.exe,0"
    "DisplayName"="Red Dead Redemption 2"
    "InstallLocation"="C:\\Program Files\\Rockstar Games\\Red Dead Redemption 2"
    '''
    # The text above is indented with the code; system.reg lines start at column 0.
    (pfx / "system.reg").write_text("\n".join(
        line[4:] if line.startswith("    ") else line for line in reg.split("\n")) + "\n")
    return pfx
