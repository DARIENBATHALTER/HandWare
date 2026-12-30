# PlayStation on a Macintosh

A PS5 streams to this computer the way it does to Sony's Remote Play app. HandWare turns each picture into black and white, and sends it on to the Mac. It works, it is responsive, and it is gloriously silly. Expect 10 to 15 pictures a second on a Macintosh SE.

You need the HandWare firmware (see `../firmware`), a PS5 on your network, and Homebrew.

```
./install --playstation         # builds the helper, a few minutes
python3 playstation/pair.py     # once: introduces it to your PS5
```

macOS asks once whether "HandWare PlayStation" may use the local network. Say yes.

**Pairing.** Sony's own sign-in page opens in your browser. Your password goes to Sony and nowhere else. The PS5 then gives this computer a key of its own, kept in `~/.handware/playstation/ps5.json`. Delete that file to forget the PS5.

**Playing.** PlayStation is in the glove menu. Its page lists the keys. `-` and `=` change the size, `\` changes the contrast, and holding the `~` key leaves. A DualSense or other controller paired to this computer works too. Test Drive needs no PS5.

## License

The helper is built on [chiaki-ng](https://github.com/chiaki-ng/chiaki-ng), so this folder is under the GNU Affero GPL 3, like theirs. See `LICENSE` in this folder. The build script downloads their source at a fixed commit. The helper is a separate program that the server talks to through a pipe.

Not affiliated with Sony. PlayStation is their trademark.
