# 登录页素材与维护

登录页按用户提供的视觉参考实现：社区夜景、蓝色光效、半透明登录卡片、四类场景介绍。
网页组件使用 HTML/CSS/SVG，品牌图形按参考图简化重绘（非原始品牌矢量文件）；后续可直接替换 SVG。
飞书 OAuth 入口、应急账号登录和服务端权限逻辑保持原有实现。

## 素材

使用内置 `image_gen` 工具生成，并转码为 WebP，未使用 CLI/API fallback。
图片为视觉示意，不代表实际地块、设备状态或实时识别结果。

- `web/assets/login/community.webp`：1672 × 941，社区背景；以用户参考图为编辑目标，移除全部 UI 与文字。
- `web/assets/login/scenes.webp`：1200 × 800，单张四宫格场景图；CSS 分别展示四个象限。
- `web/login.css`：登录页独立样式。760px 及以下为单列登录入口、两列场景介绍。
- `web/index.html`：真实文字、登录入口和可折叠权限说明。品牌与场景图标为内联 SVG。

## 使用的提示词

### 社区背景（参考图编辑）

Edit the attached reference into a clean photographic background asset for the SAME AI property-inspection login page. Keep the reference's luxury Chinese residential community at blue hour, warm illuminated entrance canopy and stone wall on far left, residential towers above, landscaped trees and pathway, security CCTV camera at upper left around x30% y18%, bins at lower left around x12% y66%, subtle thin cyan camera projection beams and flowing blue light trail along the lower pathway. Remove ALL UI overlay: remove top logos and ALL text/lettering, central login glass panel, all four right-side category cards and their images, all floating alert labels, footer slogans. Fill removed areas with believable continuous residential landscape. Keep the entire center and right half dark navy with soft atmospheric landscape detail so white interface text/cards can be overlaid later. No text at all, no logos, no interface panels, no typography, no watermark. Photorealistic cinematic architectural photography, sharp left camera/entrance details, natural warm/cool contrast, premium and restrained tech effect. Wide 16:9 composition, high quality. This is a background asset, not a screenshot or a UI mockup. Save the generated asset for use in the project.

### 场景图（新生成）

Use case: photorealistic-natural. Asset type: a single four-frame photographic contact sheet used as one CSS sprite image on a Chinese residential property AI inspection login page. Make a precise 2 by 2 grid, four equally sized rectangular landscape photographs, absolutely no gaps, borders, text, logos, icons or labels. Overall aspect ratio 3:2, each cell 3:2. Top left: lush premium Chinese residential garden pedestrian path, manicured shrubs and high-rise apartments, clean welcoming daylight, no people. Top right: white sedan driving on a clean residential community road surrounded by trees and apartments, refined blue-hour light. Bottom left: professional security operations room viewed from behind a seated uniformed male guard, multiple blue CCTV monitors on wall showing small residential scenes, no readable text or marks anywhere. Bottom right: residential gated entrance with boom barrier, gatehouse, a uniformed security guard seen from behind on the right, small vehicle in background, no text on clothing. Natural realistic architectural photography, high detail, cohesive slightly cool color grading, premium property-management branding. Four distinct scenes filling each exact quadrant edge-to-edge. This is photography only, no user interface.

## 验证

- 1672×941、1366×768、1024×768、390×844、320×568：首屏登录按钮可见，无横向溢出。
- 飞书入口、权限说明、`?local=1`、应急登录错误提示、飞书未启用时的账号入口。
- 登录后地图缩放、面板拖拽、趋势详情、场景筛选、手机明细回归。
