# PlotterFeeder

## Overview 

ESP32 Firmware to feed HPGL (a control language for plotters) to a pen plotter. For info about HPGL, see wikipedia and the original [Programming Manual](https://raw.githubusercontent.com/xHain-hackspace/PlotterFeeder/master/7550A_ProgrammingManual_OCR.pdf) included in this repo.

This project uses an ESP32 board in connection with a suitable RS232 level shifter to control HP Plotters, in our case a HP 7550A. See [https://www.sparkfun.com/tutorials/215](https://www.sparkfun.com/tutorials/215) for details on why you need a level shifter.

The hardware basically consists of 5 LEDs, 5 Buttons, and a RS232-to-TTL level shifter which interfaces to the plotters data-in, data-out, and buffer-full signal lines (plus ground connection). There is a very rudimentary hardware documentation available in [this folder](hardware).

There are multiple things that the code can do: standalone plot from flash, plot via WiFi, remote control via Wifi, and play games.

### Plot from Flash

When pressing one of the 5 input buttons, data is sent from flash to the plotter. The data is defined in [src/vectors.h](src/vectors.h) and HPGL data for vector graphics can easily be generated from Inkscape (Extensions->Export->Plot. For settings, see [svgs/plotter-settings.png](svgs/plotter-settings.png), then copy the HPGL data string from the debug output and insert into [src/vectors.h](src/vectors.h). You may need to break a large string into multiple smaller strings if you experience crashes or unstable behavior.

### Plot via WiFi

Clients can send HPGL data to the plotter via Wifi. The plotter can operate in two modes: Access Point and Station mode. You can switch between these modes by setting `WIFI_MODE` in [src/main.cpp](src/main.cpp#L33).

Access point mode is currently being used as the default. In access point mode, the plotter opens its own WiFi access point. The corresponding settings are defined in [src/main.cpp](src/main.cpp#L34-L38). With standard settings, you should be able to connect to "harryplotter" with password "plotterharry" (`AP_SSID`/`AP_PASSWORD` in src/main.cpp). You will need to give yourself a static IP of e.g. `192.168.4.42`, as there is no DHCP implemented. Once connected, use [src/send_HPGL_wifi.py](src/send_HPGL_wifi.py) to send data to the plotter. The data will simply be handed over to the plotter as-is. Thus, you can send any valid HPGL commands. For testing, try absolute positioning commands and see if the plotter moves. E.g. use a text file with `PA 0,0;PA 1000,1000;` as input or generate data from some simple graphic in Inkscape. This is also a good way to quickly test your own HPGL code.

The plotter answers over the same connection: after each chunk of data the ESP32 replies `OK` once the data has been handed to the plotter (not drawn yet). Replies to HPGL output instructions such as `OA;` (pen position), `OS;` (status), `OE;` (error) or `OI;` (model) are passed back as lines ending in `\r`. `OA;` is only answered after everything sent before it has been drawn, so a client can use it to wait for the plotter. [src/probe_feedback.py](src/probe_feedback.py) shows everything that comes back.

In station mode, the plotter will connect to an existing WiFi network. You can configure the corresponding SSID and password using the settings in [src/main.cpp](src/main.cpp#L34-L36). Once the plotter is connected, any other client inside the network can use [src/send_HPGL_wifi.py](src/send_HPGL_wifi.py) to send data as mentioned above.

### Remote control via Wifi

The setup for this is the same as for [Plot via WiFi](#plot-via-wifi). You can use [src/remotecontrol_wifi.py](src/remotecontrol_wifi.py) to control the plotter pen with a USB joystick over WiFi. Use the joystick to move the pen and hold the button to put the pen down. Have fun akwardly drawing things in a completely overengineered way. :)

### Play Games

Buttons can also trigger games if configured so in [src/main.cpp](src/main.cpp). Instead of calling `send_buffered()` to send data from flash to the plotter, a game can be run when the corresponding button is pressed. `dart_game()` is a game where the plotter will draw a target and then rapidly move the pen randomly and when the user presses the button again, an arrow is 'shot' (=drawn) at the current position. The user can then 'shoot' a few more arrows and finally the achieved total score will be plotted and the paper ejected.

### Hex Explorer

A maze game played on the plotter with a gamepad. It runs on a laptop and only sends HPGL to the plotter over WiFi; see [Hex Explorer](#hex-explorer-1) below for everything about it.

### Firmware update over WiFi (OTA)

After the first flash over USB, new firmware can be uploaded over WiFi. Boot with WiFi on (button 1 joins the network, button 2 opens the access point) and wait until the LEDs swipe: updates are only accepted while the plotter is idle, not while it plots or a client is connected. During the upload the LEDs fill up as a progress bar, then the ESP32 reboots.

Set `OTA_PASSWORD` in `src/wifi_password.h` (see the example file), then:

```sh
export PLOTTER_OTA_PASSWORD='<your OTA_PASSWORD>'
pio run -e ota -t upload                              # station mode, finds harryplotter.local
pio run -e ota -t upload --upload-port 192.168.4.1   # access point mode
```

Without `OTA_PASSWORD` the firmware accepts updates from anyone on the network and prints a warning on the serial console.

## Hex Explorer

A maze game on paper. The raised pen is the player: you steer it with a gamepad through a maze that the plotter draws piece by piece as you explore it. Find the keys, open the doors, take the sword, beat the monster and reach the treasure chest. When a game ends, the page is ejected as a souvenir and the next game starts by itself on a fresh page.

The game runs on a laptop (macOS or Linux, Python 3.9+). The ESP32 only passes HPGL through, so changing the game needs no flashing.

### The game

- **Maze.** The page is filled with hexagons (edge length 17 mm, about 43 of them on A4). Each edge between two hexagons is a wall or a passage. There is exactly one way between any two hexagons. The whole maze is generated from a random *seed* before the game starts.
- **Fog of war.** At the start only the hexagon in the middle is drawn. Entering a hexagon draws its walls and doors. Items, the chest and monsters in the six hexagons around it are drawn too, even behind walls, so nothing stays hidden in a hexagon you walked around.
- **Doors and keys.** Two doors lie on the way to the chest. A door is drawn as two posts in the wall with a circle or a triangle between them. Each opens with the key whose handle has the same shape. Walk into the door with the key in the inventory and it opens.
- **Monsters.** Two ghosts: one blocks the way to the chest, the other one guards a side branch. Without the sword, walking into a monster costs a heart (once per push, not while you keep pushing).
- **Fight.** With the sword, walking into a monster starts the fight: the pen jumps to random spots around the monster, staying 0.7 s on each, as in the dart game. Press button 4 while the pen is on the monster to beat it. A miss leaves a small cross where the pen was; every fifth miss costs a heart. Let go of the stick and move it again to step back from the fight.
- **Hints.** Three short texts are plotted next to the hearts, each the first time it applies: `Locked door - find key` (running into a locked door), `Monster - find sword to fight` (a monster appears and you have no sword), `Fight - aim and press 4 to hit` (the first fight). Switch them off with `Config.hints`.
- **Hearts.** You have three. With none left the game is over.
- **Goal.** Reach the treasure chest. It lies as far from the start as the maze allows, behind both doors and the monster.
- **Always solvable.** The generator places everything in the order you need it (key O, door O, sword, monster, key T, door T, chest) and then plays the maze by its own rules as a check before the game starts.

Nothing is ever erased, so every change adds ink: a picked-up item, a used key, a lost heart and a beaten monster are crossed out, an opened door gets a stroke through it. The strip at the bottom of the page holds the inventory box (left), the three hearts, the hints and at the end the result: `TREASURE FOUND 4:12  seed 123456` or `GAME OVER  seed 123456`. With the seed you can replay the same maze.

### Controls

| | Gamepad | Keyboard (`--keyboard`) |
|---|---|---|
| Move | d-pad or left stick, 8 directions | `w` `a` `s` `d` |
| Strike in a fight (with `--no-eject` also: start the next game) | button 4 | `f` or space |
| Overview: the pen moves to a corner while held, so the whole page can be seen | hold button 3 | hold `v` |
| Something hangs: check the plotter and set it up again | unplug the gamepad and plug it in again | `r` |
| Quit | Ctrl-C in the terminal | `q` |

The player slides along slanted walls, so holding one direction gets you through most passages. Quitting puts the pen away and does not eject the page. It also works while the program waits for the plotter or for the connection.

After a game, won or lost, the page is ejected and the next maze starts as soon as the new page is loaded, without a button press. A direction or button still held from the last game is ignored until you let go. With `--no-eject` the next game waits for button 4, so that it does not draw on the old page.

### What you need

- The PlotterFeeder with the firmware from this branch (port 1337 has to forward the plotter's replies, see [Plot via WiFi](#plot-via-wifi)).
- An HP 7550A (or another HPGL plotter that answers `OA;`, `OH;`, `OI;` and `ESC.O`), in REMOTE, with paper loaded and a pen in stall 1. For the automatic page eject at the end of a game the plotter's automatic paper feed has to be on; otherwise use `--no-eject`.
- A laptop with Python 3.9+ and a USB gamepad (or just the keyboard).

### Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Boot the ESP32 and press **button 2** while LEDs 1-3 are lit: it opens the WiFi `harryplotter` (password `plotterharry`, see `AP_SSID`/`AP_PASSWORD` in [src/main.cpp](src/main.cpp)). There is no DHCP, so the laptop needs a fixed address.

macOS:

```sh
networksetup -setairportnetwork en0 harryplotter plotterharry
networksetup -setmanual Wi-Fi 192.168.4.42 255.255.255.0 192.168.4.1
# back to normal afterwards:
networksetup -setdhcp Wi-Fi
```

Linux (NetworkManager):

```sh
nmcli device wifi connect harryplotter password plotterharry
nmcli connection modify harryplotter ipv4.method manual ipv4.addresses 192.168.4.42/24
nmcli connection up harryplotter
```

Then start the game:

```sh
.venv/bin/python src/explorer_client.py
```

The client waits until the plotter is ready and tells you what is missing (cover open, no paper, VIEW state, no connection).

### Options

| Option | Effect |
|---|---|
| `--keyboard` | play with the keyboard in the terminal instead of a gamepad |
| `--once` | stop after one game (default: game after game) |
| `--seed N` | use maze `N` for the first game |
| `--no-eject` | keep the page in the plotter when a game ends; the next game starts with button 4 |
| `--host H`, `--port P` | plotter address (default `192.168.4.1`, port `1337`); use `--host harryplotter` in station mode |
| `--log FILE` | where lost connections and errors are written (default `~/hex_explorer.log`) |
| `--dry-run FILE` | no plotter: write the HPGL to `FILE` |
| `--manual` | plot the instruction sheet (English, one page) instead of playing; no gamepad needed |
| `--list` | show what the gamepad sends, without connecting |
| `--pad N` | use the N-th gamepad (pygame only) |

Try it without a plotter and look at the result:

```sh
.venv/bin/python src/explorer_client.py --keyboard --once --dry-run /tmp/walk.hpgl
.venv/bin/python src/hpgl_preview.py /tmp/walk.hpgl walk.png
```

### Instruction sheet

`explorer_client.py --manual` plots one page for people who have not played before, with the essentials only: six lines, each a symbol and one short sentence (move, key and door, sword and monster, fight, hearts, chest). The text is in [src/manual.py](src/manual.py). It uses the plotter's own characters (`LB`) with `SI` for the size, which applies to that page only. Preview it without a plotter:

```sh
.venv/bin/python src/explorer_client.py --manual --dry-run /tmp/manual.hpgl
.venv/bin/python src/hpgl_preview.py /tmp/manual.hpgl manual.png --no-travel --scale 0.2
```

### Gamepads

The client reads gamepads in two ways:

- **pygame (SDL).** Works with nearly every gamepad on Linux and with most on macOS. D-pad (hat or axes 0/1) and left stick move, button 4 strikes, button 3 shows the overview (`FIRE_BUTTON`, `VIEW_BUTTON` in `explorer_client.py`, if your pad numbers them differently).
- **HID directly** ([src/hid_gamepad.py](src/hid_gamepad.py), needs `hidapi`). For pads that SDL does not list on macOS. Known so far: `07b5:0312` "USB Game Controllers".

Which one is used:

- **macOS:** a pad known to `hid_gamepad.py` is read over HID, every other pad over pygame.
- **Linux:** pygame first. The kernel's joystick driver handles these pads, and reading `/dev/input/js*` and `/dev/input/event*` needs no extra permission on common desktop distributions (the logged-in user gets access; otherwise add yourself to the `input` group). HID is only the fallback if pygame finds no pad.

Check your pad with `.venv/bin/python src/explorer_client.py --list`: every direction should print `direction: w` (or `a`, `s`, `d`, diagonals like `wd`).

Reading a pad over HID on Linux needs access to its `/dev/hidraw*` device. If you want that, add a udev rule, for the known pad:

```sh
echo 'SUBSYSTEM=="hidraw", ATTRS{idVendor}=="07b5", ATTRS{idProduct}=="0312", TAG+="uaccess"' \
  | sudo tee /etc/udev/rules.d/70-plotter-gamepad.rules
sudo udevadm control --reload && sudo udevadm trigger
```

To add another pad to `hid_gamepad.py`: read its raw reports with `hidapi` while pressing each direction and button (`hid.device().open(vendor, product)`, then `read(64)` in a loop), work out which bytes hold stick, d-pad and buttons, and add the vendor/product id with that layout to `KNOWN_PADS`. `--list` then shows the raw reports and the decoded direction.

The Linux path has not been tested on a Linux machine yet; the macOS path is the one used at the plotter.

### How it works

```
gamepad -> explorer_client.py -> hexplore.py (game logic, no I/O)
                |                    |  HPGL strings
                v                    v
           plotter_link.py  --TCP 1337-->  ESP32  --RS232-->  plotter
                             <-- OK / replies --
```

- **[src/hexplore.py](src/hexplore.py)** holds the maze generator and the rules. It knows nothing about plotters or gamepads: it gets a direction per tick and writes HPGL to a `pen` object with `send(hpgl)` and `sync()`. That makes it testable and lets `--dry-run` write a file.
- **[src/plotter_link.py](src/plotter_link.py)** talks to port 1337. The ESP32 answers `OK` for each piece of data it handed to the plotter and passes the plotter's replies back as lines ending in `\r`.
  - *Sync:* the plotter answers `OA;` only after everything before it has been drawn. After each drawing the game waits until the plotter's buffer is empty (`ESC.O`), then sends `OA;` and waits for the answer, so the player cannot run ahead of the pen.
  - *Flow control:* while the plotter's buffer (1024 bytes) is full the ESP32 stops reading and answers nothing. The client therefore never sends more than 800 bytes ahead of the pen.
  - *Damaged data:* TCP protects the way to the ESP32, but nothing protects the serial line from there to the plotter. After each drawing the client reads the plotter's errors (`ESC.E` for the line, `OE;` for HPGL). If something arrived damaged it is drawn again, up to three times. All errors are written to the log.
  - *Resync:* plugging the gamepad in again (or `r` on the keyboard) clears the plotter's input and errors, takes the pen, moves it back to where it was and repeats what was not confirmed. It also ends a wait that hangs.
  - *Status:* `ESC.O` is answered at once, even when the plotter holds all HPGL (cover open, no paper). The client uses it to tell the player what is wrong, and after `PG;` to see when the new page is loaded. An open cover, missing paper or a long drawing never count as an error.
  - *Lost connection:* the client remembers everything the plotter has not confirmed with `OA;`. If the connection breaks, or nothing at all comes back for 10 s, it connects again for as long as it takes, clears what the plotter has not drawn yet (`ESC.J`, `ESC.K`; this also ends a half received label or line), takes the pen again and repeats the unconfirmed part. The same game goes on on the same page; a few lines may be drawn twice.
  - Only one query may be on its way. If a second one arrives while the plotter still sends the first reply, the plotter ignores it and shows I/O error 10 (invalid output request).
- **[src/explorer_client.py](src/explorer_client.py)** reads the input, runs the game loop (one step every 60 ms while a direction is held), runs the fight and starts game after game.
- The game only sends `SP`, `PU`, `PD`, `LB` (the instruction sheet also `SI`) and, between games, `IN` and `PG`, plus the queries `OA`, `OE`, `OH`, `OI`, `ESC.E` and `ESC.O` and, to clear the plotter's input, `ESC.J` and `ESC.K`. It never sends instructions that change the plotter's stored configuration.
- The plot area comes from the plotter (`OH;`), so the maze fits the loaded paper. The same seed gives a different maze on a different page size.

### Tuning

| What | Where | Default |
|---|---|---|
| Hexagon size | `Config.tile_size` in `hexplore.py` | 675 (17 mm); smaller = bigger maze |
| Walking speed | `Config.step` in `hexplore.py`, `TICK` in `explorer_client.py` | 100 units per 60 ms, about 4 cm/s |
| Number of monsters | `Config.monsters` | 2 |
| Hearts | `Config.hearts` | 3 |
| Misses per heart | `Config.misses_per_heart` | 5 |
| Fight: time per spot | `FIGHT_TICK` in `explorer_client.py` | 0.7 s |
| Fight: how far the pen jumps, hit zone | `Config.fight_spread`, `Config.hit_radius` (in hexagon radii) | 1.1, 0.45 |
| Maze character | `Config.branching` | 0.3 (0 = long corridors, 1 = many dead ends) |

40 plotter units are 1 mm.

### Tests and tools

```sh
.venv/bin/python -m unittest discover -s test/py
```

That takes about two minutes. The test classes do not depend on each other, so they can also run at the same time, for example `PYTHONPATH=test/py .venv/bin/python -m unittest test_connection.WholeGame`.

The tests cover the hexagon math, the generator (600 seeds are checked for solvability, a bot plays 150 mazes to the end, another one does it with the eight gamepad directions only), the rules (walls, doors, hearts, fight), the gamepad report decoding, and whole games against an imitated ESP32 and plotter ([test/py/fake_plotter.py](test/py/fake_plotter.py)) that lose the connection in all kinds of places, damage data on the serial line and answer overlapping queries with error 10. They also write a played and a fully revealed maze to `/tmp/hexplore_demo.hpgl` and `/tmp/hexplore_full.hpgl` for `hpgl_preview.py`.

- [src/probe_feedback.py](src/probe_feedback.py) checks what comes back from the plotter over port 1337 and writes a report to `/tmp`. The pen stays up. Use it first when the game does not get answers.
- [src/hpgl_preview.py](src/hpgl_preview.py) renders HPGL (`PU`/`PD`, text with `LB`/`SI`) to a PNG; needs Pillow. Text is drawn with a monospace font at the plotter's spacing, so it shows the room it takes, not the exact letter shapes.

### Troubleshooting

- **`plotter not ready: cover is open` / `no paper loaded` / `in VIEW state`:** fix it at the plotter, the client continues by itself.
- **No answer from the plotter at all:** run `src/probe_feedback.py --quick`. Only `OK` and no replies means the ESP32 runs an older firmware or the plotter's data-out line is not connected.
- **`Connection to the plotter lost`:** leave the program running, it goes on with the same game once the connection is back. If the ESP32 restarted, press **button 2** while LEDs 1-3 are lit and check that the laptop is in the `harryplotter` WiFi again (macOS may have switched to another network). Each lost connection is written to `~/hex_explorer.log` with time, kind of error and the place in the code.
- **`cannot reach 192.168.4.1`:** is the laptop in the `harryplotter` WiFi with a `192.168.4.x` address, and was button 2 pressed when the ESP32 started?
- **The plotter shows an I/O or HPGL error, or the game hangs:** unplug the gamepad and plug it in again (keyboard: `r`). `~/hex_explorer.log` shows which errors the plotter reported: 10 = overlapping queries, 15 = damaged on the serial line (check cable, ground and level shifter), 16 = plotter buffer overflow (check the buffer-full line).
- **`the ESP32 does not answer`:** it serves one client at a time. An earlier one that has been silent for 5 s is dropped for a new one; older firmware hangs on it. Press its reset button, then button 2.
- **`No gamepad found`:** check `--list`. On macOS the terminal may need permission under Privacy & Security > Input Monitoring.
- **The page is not ejected:** the plotter needs its automatic paper feed; with manual feed take the page out yourself and use `--no-eject`.
- **The next game does not start after the eject:** the plotter waits for a new page. Put paper in the tray and load it at the plotter.

## Testing Plotters via USB-Serial Adapters

To test your designs via Inkscape plotter plugins or similar scripts, you can use an USB-serial adapter instead of the plotter feeder hardware and make a cable with the following connections. (These are an example, you might have to adapt them to your specific plotter.) Be aware that some cheap adapters will not produce the correct RS232 negative and positive voltages for this to work. E.g. they might produce 0V and +5V instead of -5V and +5V. If unsure, simply measure the voltages on the data lines of your adapter. This cable can be used with RTS/CTS flow control. Make sure your plotter is set up correctly, and also be aware of different pinout on different plotters, check e.g. chapter 16 in the [programming manual](https://raw.githubusercontent.com/xHain-hackspace/PlotterFeeder/master/7550A_ProgrammingManual_OCR.pdf) or the pinouts in the manual of your specific plotter. A good place to find manuals is the 'product documentation' link on the plotter sites at http://www.hpmuseum.net/exhibit.php?class=4&cat=24 .

| D-sub 9 female connector (USB-serial Adapter side) pin number | D-sub 25 connector (plotter side, male for HP7470A, female for HP7550A) pin number |
|---------------------------------------------------------------|---------------------------------------------------|
| 1                                                             | no connection                                     |
| 2 (RXD, to PC)                                                | 2 (TD, transmitted data, from plotter)            |
| 3 (TXD, from PC)                                              | 3 (RD, received data, to plotter)                 |
| 4                                                             | no connection                                     |
| 5 (Ground)                                                    | 7 (SGND, signal ground)                           |
| 6 (DSR, to PC)                                                | 4 (RTS, request to send, from plotter)            |
| 7                                                             | no connection                                     |
| 8 (CTS, to PC)                                                | 20 (DTR, data terminal ready, from plotter)       |
| 9                                                             | no connection                                     |

For HP7550A, you should use a *female* D-sub 25 connector on the *computer/modem* port. Set the plotter to the following settings:
Standalone/Eavesdrop -> use Standalone, Remote/Local/Standby -> use Remote, use RTS/CTS flow control on the PC.

