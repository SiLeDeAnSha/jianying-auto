# 竖屏可读性与采访包装

这三个命令只读素材，在指定的新路径产出文件，不启动剪映，不覆盖同名输出。需要自选字体时传本机 TTF/OTF/TTC 路径。

## 模拟手机横片播放

~~~bash
python scripts/cover_tools.py mobile-preview 封面.png --out 手机预览.png \
  --text-box '主标题:220,180,870,80' --text-box '采访字幕:250,870,580,54'
python scripts/cover_tools.py mobile-preview 成片.mp4 --at 8.2 --out 手机预览-采访.png
~~~

默认宽 390 px，画布 9:16；视频按原比例放进画布，16:9 横片正常上下留黑，不裁切。可用 `--width` 改宽度。`--text-box` 可重复传入，四个数是源帧上的 x、y、宽、高；图和 JSON 都报告手机上的估算高度。不做 OCR、不模拟微信按钮或系统缩放，需核对哪个字就框哪个字。

## 采访人物名牌

~~~bash
python scripts/cover_tools.py render-namecard --name 夏老师 \
  --line1 '学校·课程教师' --line2 '获奖团队成员' \
  --out 夏老师.png --bg-sample 采访帧.jpg
python scripts/cover_tools.py render-namecard --batch 人物.json --out-dir 采访名牌
~~~

输出 1920×1080 透明 PNG，作为图片放在视频上方。默认 `navy_card` 是白色衬线人名 + 深蓝圆角身份底板；`--preset minimal_shadow` 不带底板。`--letter-spacing`（0–15 px）用来调字距；中点不用手敲空格。`--highlight` 设置第二行的颜色。缺中文字体时用 `--name-font` 和 `--identity-font` 指定。版面装不下时直接报错，不缩到难以辨认。

`--bg-sample` 用采访画面所在时刻的截图，报告采样区内的近似 WCAG 最低对比度，不把阴影算进去。亮背景先试有底板预设；如果独立的人名仍压在亮处，换位置或把该区域压暗。不要凭画面推测职务；第二行可填和本片相关且已核实的身份。

批量 JSON 是对象数组，每项必填 `name`、`line1`、`line2`；可指定 `output`（不含目录的 PNG 文件名）、`preset`、`letter_spacing`、`highlight`、`name_font`、`identity_font`、`bg_sample`。相对文件路径从 JSON 所在目录解析。省略 `output` 时生成 `namecard-01.png` 等；`--out-dir` 必须为新目录。

## 证书、红头文件动态引子

~~~bash
python scripts/cover_tools.py render-doc-intro 证书.pdf \
  --title '2026·应用能力大赛' --subtitle '获奖作品' --credit '学校编辑部' \
  --out 证书引子.mp4
~~~

输入 PDF 首面或 PNG/JPG。默认 3.6s、25fps、深藏蓝（`--background navy`，或 `charcoal`），输出 1920×1080 H.264 MP4，无音轨。左侧证书带柔阴影和轻推镜，右侧文字静止，文字左右安全边距最少 12%。`--duration` 和 `--fps` 可调整，实际时长以整帧为准。PDF 本机依次尝试 Poppler 的 `pdftoppm`、macOS 的 `sips` 和 `qlmanage`，都失败时先手动把首页转为 PNG/JPG。可用 `--font` 指定本机字体。
