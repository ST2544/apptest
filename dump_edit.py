import uiautomator2 as u2

d = u2.connect("10ADB61ASQ0019K")
els = d(className="android.widget.EditText").all()
for idx, el in enumerate(els):
    print(f"[{idx}] ====")
    print(el.info)
