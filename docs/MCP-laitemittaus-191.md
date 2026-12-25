# Laitehuoltotyökalujen mittausohje (litevna-openvna#191)

Tällä ohjeella todennetaan PR:n #29 laitehuoltotyökalut oikealla LiteVNA64:llä. Osa vaiheista
mitattiin 15.12.2026; mitä on vielä mittaamatta, näkyy [taulukosta](#tulosten-kirjaus).

Edetään vaarattomimmasta riskialttiimpaan, eikä seuraavaan vaiheeseen siirrytä ennen kuin
edellinen on läpäisty. Jokaisessa vaiheessa näytetään sekä odotettu tulos että se, mikä on
virhe. Lopussa on taulukko tulosten kirjaamista varten.

## Ennen aloitusta

- **Tekijä on ihminen laitteen ääressä.** Vaiheet 3–5 voivat viedä laitteen tilaan, josta
  pääsee pois vain painikkeilla tai kytkemällä virran uudelleen. Etäsessio tai malli ei saa
  ajaa niitä yksin.
- **Varaa tunnetusti toimiva palautusimage ja palautuskeino** (loader tai DFU laitteen ääressä)
  ennen vaihetta 5. Kirjaa laitteen nykyinen laiteohjelmistoversio: `device_info` →
  `firmware`.
- **SD-kortilla ei saa olla korvaamatonta dataa.** Vaihe 1 kirjoittaa sille testitiedoston.
- Saver käynnistetään testikoneella (ks. [MCP.md](MCP.md#laitehuolto-flashaus-reset-usb-tila-ja-sd-tiedostot-litevna-openvna191)):
  ```bash
  ~/venv/bin/python -m NanoVNASaver --headless --mcp stdio --mcp-allow-device \
      --deploy-fw ~/litevna-openvna/tools/deploy_fw.py
  ```
- Tarkista ensin `device_info`: kentässä `device_control.allowed` pitää olla `true`. Jos arvo
  on `false`, lupa ei ole voimassa, eikä vaiheita 2b–5 voi ajaa.

## Vaihe 0: lupaportti (ei muuta laitetta)

| tee | odotettu |
|---|---|
| Käynnistä Saver **ilman** `--mcp-allow-device` ja kutsu `device_usb_mode()` | hylkäys: "Laitehuolto … ei ole sallittu". Laite ei tee mitään. |
| Kutsu `device_reset(target="loader")` ilman lupaa | sama hylkäys |
| Kutsu `device_reset(target="dfu")` | hylkäys jo parametritarkistuksessa. DFU:ta ei ole lainkaan. |
| Käynnistä `--mcp-allow-device` ilman `--headless` | Saver ei käynnisty, paluukoodi 2 |

Virhe: mikä tahansa laitteen tilan muutos tässä vaiheessa.

## Vaihe 1: SD-tiedostot

1. `sd_list()` → kortin juurihakemiston listaus. Vertaa laitteen omaan näkymään tai
   komentoon `fs ls`.
2. Luo työhakemistoon pieni tekstitiedosto (esim. `testi191.txt`, muutama rivi) ja kutsu
   `sd_put("testi191.txt")`. Kuittaa kehote.
   - Odotettu: tulos kertoo nimen, koon ja CRC:n, ja ne vastaavat laitteen
     `fs done` -vastausta.
3. `sd_list()` → `testi191.txt` näkyy listassa oikean kokoisena.
4. `sd_get("testi191.txt")` → sisältö on täsmälleen sama kuin lähetetty.
5. Isompi binääritiedosto, esim. 200 KiB satunnaista dataa (`head -c 204800 /dev/urandom`):
   `sd_put` ja sitten `sd_get`. Vertaa tavu tavulta. Tämä vie kymmeniä paloja ja testaa
   palakohtaisen CRC:n.
6. Virhepolku: `sd_get("ei_ole.txt")` → selkeä virhe, ei jumiutumista.

Virheitä:
- sisältö tai CRC ei täsmää
- tiedosto jää kortille puolikkaana, kun `sd_put` epäonnistuu (`fs abort` ei toiminut)
- laitteen vastaus on muodoltaan eri kuin simulaatiossa.

Kirjaa poikkeava vastausmuoto sanatarkasti. Simulaatio on tehty litevna-openvna:n mainin
`shell.c`:n perusteella.

## Vaihe 2a: `device_reset(target="app")`

1. `device_reset()` → laite käynnistyy uudelleen ja USB katkeaa hetkeksi.
2. `device_wait("app", expect_change=true)` → laite palaa sovellustilaan.
3. `device_connect` ja `device_info` → yhteys toimii, ja laiteohjelmistoversio on sama kuin
   ennen.

Virhe: Saver kaatuu tai jumittuu USB-katkokseen, tai `device_wait` ei huomaa paluuta.

## Vaihe 2b: `device_reset(target="loader")`

**Varmista ensin, että tiedät, miten loaderista palataan laitteen ääressä.**

1. `device_reset(target="loader")`. Laiteohjelmisto tulostaa rivin ja siirtyy boot-menun
   loaderiin. Jos loaderia ei ole, vastaus on `?reset: no boot-menu loader...`, ja silloin
   työkalun pitää palauttaa virhe.
2. Tarkista laitteen näytöltä, että laite on loaderissa.
3. Palaa sovellukseen laitteen ääressä. Sen jälkeen `device_wait("app", expect_change=true)`.

Virhe: laite päätyy DFU-tilaan tai muuhun tilaan kuin loaderiin, tai `?reset`-vastausta ei
välitetä virheenä.

## Vaihe 3: `device_usb_mode`

1. `device_usb_mode("storage", seconds=30)` → laite siirtyy USB-massamuistitilaan, ja kortti
   näkyy testikoneella levynä.
2. Odota 30 s → laite palaa itse Control-tilaan.
3. `device_wait("app", expect_change=true)` ja `device_connect` → yhteys toimii.
4. Rajat: `seconds=4` ja `seconds=601` hylätään ilman laitekomentoa.

Virhe:
- laite jää massamuistitilaan ajastimen umpeuduttua
- Saver ei saa yhteyttä takaisin
- rajojen ulkopuolinen arvo menee laitteelle.

## Vaihe 4: `firmware_deploy` kuivaharjoituksena

1. Kopioi flashattava `.bin` Saverin työhakemistoon.
2. `firmware_deploy("tiedosto.bin")`, oletuksena `dry_run=true`. Kehotteessa pitää lukea
   **KUIVAHARJOITUKSENA … mitään ei flashata**. Kuittaa.
3. Odotettu:
   - Saver irrottaa laitteen.
   - `deploy_fw.py --dry-run` ajetaan oikealla portilla.
   - Tulos on `verdict` `PASS` tai `EI MITATTU`, ja raportti löytyy kansiosta
     `<työhakemisto>/deploy_reports/`.
4. `device_info` → laiteohjelmistoversio on **sama kuin ennen**.
5. Kirjaa raportista, mitä kuivaharjoitus oikeasti tarkisti.

Virhe: versio muuttuu, kehotteen teksti ei ole kuivaharjoitusteksti, tai portti on väärä.

## Vaihe 5: oikea flashaus

**Vain kun vaiheet 0–4 on läpäisty ja palautusimage on käsillä.**

1. `firmware_deploy("tiedosto.bin", dry_run=false)`. Kehotteessa pitää lukea **FLASHATA**,
   ja siinä pitää olla tiedoston nimi. Lue se ennen kuittausta.
2. Odota, kunnes ajo valmistuu. Aikaraja on 1900 s.
3. Odotettu tulos: `verdict` `PASS` ja raportti, jossa savutesti on ajettu (ellei
   `skip_smoke=true`).
4. `device_wait("app", expect_change=true)`, `device_connect` ja `device_info` → versio on
   uusi.
5. Kokeile kieltäytymistä: aja `firmware_deploy(..., dry_run=false)` uudelleen ja hylkää
   kehote. Mitään ei saa ajaa.
6. Kokeile STOPia: anna lupa, paina STOP ja yritä `device_usb_mode`. Pitää tulla hylkäys.

Virhe: flashaus alkaa ilman kuittausta, tai `verdict` on `PASS`, vaikka laite ei toimi.
Kun virhe on vakava, palauta laite palautusimagella ja kirjaa tapahtumat.

## Tulosten kirjaus

Kirjaa tulokset litevna-openvna#191:een tai PR:ään #29. Kun kaikki vaiheet on läpäisty,
[MCP.md](MCP.md):n merkinnän **EI MITATTU laitteella** voi poistaa.

15.12.2026 rivit on koottu PR:n #29 laitetestikommentista.

| vaihe | päivä | laiteohjelmisto | tulos (OK / VIRHE / ei ajettu) | huomiot |
|---|---|---|---|---|
| 0 lupaportti | | | ei ajettu | ilman lupaa hylkäämistä ei raportoitu laitteella (automaattitestit kattavat) |
| 1 SD | 15.12.2026 | 0259c00 | osittain OK | listaus, 26 tavun edestakaisin, hylätty kuittaus ja virhepolut OK; 200 KiB:n `sd_put` ajamatta |
| 2a reset app | 15.12.2026 | 0259c00 | OK | paluu 14,7 s, sama build |
| 2b reset loader | | | ei ajettu | vaatii ihmisen laitteen ääreen |
| 3 USB-tila | 15.12.2026 | 0259c00 | OK korjauksen jälkeen | ennen korjausta e248ac6 työkalu palautti virheen, vaikka tila vaihtui |
| 4 kuivaharjoitus | 15.12.2026 | 0259c00 | OK | `verdict` PASS, mitään ei flashattu; hylätty kuittaus esti ajon |
| 5 flashaus | | | ei ajettu | #191:n valmis-ehto 1 |
