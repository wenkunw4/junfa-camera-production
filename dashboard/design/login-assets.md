# 登录页素材与维护

登录页按用户提供的视觉参考实现：社区夜景、蓝色光效、居中半透明登录卡片。
网页组件使用 HTML/CSS/SVG；品牌直接使用用户附件原图，不重绘，桌面及手机均位于左上角。页面使用 SVG 颜色滤镜去掉白底、把深色文字显示为白色，红色图形和分隔线保留。
飞书 OAuth 入口、应急账号登录和服务端权限逻辑保持原有实现。

## 素材

背景使用内置 `image_gen` 工具生成，并转码为 WebP，未使用 CLI/API fallback。Logo 保留附件 PNG 原始像素。
图片为视觉示意，不代表实际地块、设备状态或实时识别结果。

- `web/assets/login/community.webp`：1672 × 941，社区背景；以用户参考图为编辑目标，移除全部 UI 与文字。
- `web/assets/login/junfa-logo.png`：2048 × 358，用户本次提供的 Logo 附件。源文件保留原有像素和完整宽高比例；网页显示透明底、白色文字、红色标志。
- `web/login.css`：登录页独立样式。760px 及以下为单列布局，Logo 等比例缩放；登录卡片宽度最多 320px，在可视页面水平、垂直居中，缩小标题、按钮与底部装饰，并为应急登录长表单保留滚动。
- `web/index.html`：真实文字、登录入口；已删除场景介绍和登录权限说明。

## 使用的提示词

### 社区背景（参考图编辑）

Edit the attached reference into a clean photographic background asset for the SAME AI property-inspection login page. Keep the reference's luxury Chinese residential community at blue hour, warm illuminated entrance canopy and stone wall on far left, residential towers above, landscaped trees and pathway, security CCTV camera at upper left around x30% y18%, bins at lower left around x12% y66%, subtle thin cyan camera projection beams and flowing blue light trail along the lower pathway. Remove ALL UI overlay: remove top logos and ALL text/lettering, central login glass panel, all four right-side category cards and their images, all floating alert labels, footer slogans. Fill removed areas with believable continuous residential landscape. Keep the entire center and right half dark navy with soft atmospheric landscape detail so white interface text/cards can be overlaid later. No text at all, no logos, no interface panels, no typography, no watermark. Photorealistic cinematic architectural photography, sharp left camera/entrance details, natural warm/cool contrast, premium and restrained tech effect. Wide 16:9 composition, high quality. This is a background asset, not a screenshot or a UI mockup. Save the generated asset for use in the project.

## Logo 网页显示

`index.html` 的 `junfa-on-dark` SVG 滤镜按原图的两种主色（文字 `#231815`、红色 `#c8161d`）分别提取覆盖率，再映射到白色与原红色。输出同时与原图透明通道合成，保留透明背景、字形和抗锯齿，不重新生成文字。`login.css` 对 Logo 图片应用该滤镜，并移除容器白底。

## 验证

- 1672×941、1366×768、1024×768、390×844、320×568：首屏登录按钮可见，无横向溢出。
- 原版 Logo 的左上角位置、删除场景与权限说明、飞书入口、`?local=1`、应急登录错误提示、飞书未启用时的账号入口。
- 登录后地图缩放、面板拖拽、趋势详情、场景筛选、手机明细回归。
