import base64
import io
import os
import re
import tempfile
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from astrbot.api import logger
from astrbot.api.all import Star

from .constant import (
    DEFAULT_TEMPLATE,
)
from .utils import (
    create_qrcode,
    create_render_data,
    download_image_as_pil,
    parse_rich_text,  # Keep for compatibility if needed, though we use PIL
)

# Scaling Factor for High DPI
SCALE = 2

# Constants
CANVAS_WIDTH = 630 * SCALE
PADDING = 15 * SCALE
BG_COLOR = "#f1f2f3"  # Grayish background for the whole image
CARD_BG_COLOR = "#ffffff"

# Colors
COLOR_PINK = "#fb7299"
COLOR_BLUE = "#23ade5"
COLOR_TEXT_MAIN = "#18191c"
COLOR_TEXT_SUB = "#61666d"
COLOR_BG_GRADIENT_START = "#F38AB5"
COLOR_BG_GRADIENT_END = "#F9CCDF"

# Fonts
FONT_PATH = "C:/Windows/Fonts/msyh.ttc"
if not os.path.exists(FONT_PATH):
    FONT_PATH = "C:/Windows/Fonts/msyh.ttf"  # Fallback
# If still not found, PIL will use default, but we should try to find one.


class Renderer:
    def __init__(self, star_instance: Star, rai: bool, style: str = DEFAULT_TEMPLATE):
        self.star = star_instance
        self.rai = rai
        self.style = style
        self.fonts = {}
        self._load_fonts()

    def _load_fonts(self):
        try:
            # Reduced font sizes as requested
            self.fonts["title"] = ImageFont.truetype(FONT_PATH, 22 * SCALE)
            self.fonts["subtitle"] = ImageFont.truetype(FONT_PATH, 18 * SCALE)
            self.fonts["body"] = ImageFont.truetype(FONT_PATH, 18 * SCALE)
            self.fonts["small"] = ImageFont.truetype(FONT_PATH, 13 * SCALE)
            self.fonts["stats"] = ImageFont.truetype(FONT_PATH, 12 * SCALE)
            self.fonts["tag"] = ImageFont.truetype(FONT_PATH, 11 * SCALE)
        except Exception as e:
            logger.error(f"Failed to load fonts: {e}")
            # Fallback to default
            self.fonts["title"] = ImageFont.load_default()
            self.fonts["subtitle"] = ImageFont.load_default()
            self.fonts["body"] = ImageFont.load_default()
            self.fonts["small"] = ImageFont.load_default()
            self.fonts["stats"] = ImageFont.load_default()
            self.fonts["tag"] = ImageFont.load_default()

    async def render_dynamic(
        self, render_data: dict[str, Any], style: str | None = None
    ) -> str | None:
        try:
            if render_data.get("is_live_card"):
                return await self._render_live_card(render_data)
            else:
                return await self._render_dynamic_card(render_data)
        except Exception as e:
            logger.error(f"Render failed: {e}")
            import traceback

            logger.error(traceback.format_exc())
            return None

    async def _render_live_card(self, data: dict) -> str:
        # Download images
        banner_img = await self._get_image(data.get("banner"))
        avatar_img = await self._get_image(data.get("avatar"))
        pendant_img = await self._get_image(data.get("pendant"))
        qrcode_img = await self._get_image(data.get("qrcode"))

        # Create canvas (estimate height)
        img = Image.new("RGBA", (CANVAS_WIDTH, 2000 * SCALE), (255, 255, 255, 0))
        draw = ImageDraw.Draw(img)

        # Draw Gradient Background
        self._draw_gradient_bg(
            img,
            CANVAS_WIDTH,
            2000 * SCALE,
            COLOR_BG_GRADIENT_START,
            COLOR_BG_GRADIENT_END,
        )

        # Draw Base Plate (White/Creamy box)
        plate_x = PADDING
        plate_y = PADDING
        plate_w = CANVAS_WIDTH - 2 * PADDING

        card_w = plate_w - (30 * SCALE)  # padding 15px inside base plate
        card_content = await self._draw_live_card_content(
            card_w, data, banner_img, avatar_img, pendant_img, qrcode_img
        )

        card_h = card_content.height
        plate_h = card_h + (30 * SCALE)  # padding

        total_h = plate_h + 2 * PADDING

        # Re-create main canvas with correct height
        img = Image.new("RGBA", (CANVAS_WIDTH, total_h), (255, 255, 255, 0))
        self._draw_gradient_bg(
            img, CANVAS_WIDTH, total_h, COLOR_BG_GRADIENT_START, COLOR_BG_GRADIENT_END
        )
        draw = ImageDraw.Draw(img)

        # Draw Base Plate shadow
        shadow_box = [
            plate_x,
            plate_y + (4 * SCALE),
            plate_x + plate_w,
            plate_y + plate_h + (4 * SCALE),
        ]
        draw.rounded_rectangle(shadow_box, radius=10 * SCALE, fill=(0, 0, 0, 50))

        # Draw Base Plate
        plate_box = [plate_x, plate_y, plate_x + plate_w, plate_y + plate_h]
        draw.rounded_rectangle(plate_box, radius=10 * SCALE, fill="#FFF5EE")

        # Paste Card Content
        img.paste(
            card_content,
            (int(plate_x + 15 * SCALE), int(plate_y + 15 * SCALE)),
            card_content,
        )

        return self._save_image(img)

    async def _draw_live_card_content(
        self, width, data, banner, avatar, pendant, qrcode
    ) -> Image.Image:
        content_layer = Image.new("RGBA", (width, 2000 * SCALE), (255, 255, 255, 255))
        draw = ImageDraw.Draw(content_layer)
        y = 0

        # Banner
        if banner:
            aspect = banner.height / banner.width
            b_h = int(width * aspect)
            b_resized = banner.resize((width, b_h), Image.Resampling.LANCZOS)
            content_layer.paste(b_resized, (0, y))
            y += b_h

        # Card Body Padding
        body_padding = 15 * SCALE
        cx = body_padding
        cy = y + body_padding
        cw = width - 2 * body_padding

        # User Wrapper
        # Avatar (Reduced size: 54 -> 48)
        avatar_size = 48 * SCALE
        if avatar:
            mask = Image.new("L", (avatar_size, avatar_size), 0)
            mask_draw = ImageDraw.Draw(mask)
            mask_draw.ellipse((0, 0, avatar_size, avatar_size), fill=255)
            avatar_resized = avatar.resize(
                (avatar_size, avatar_size), Image.Resampling.LANCZOS
            )
            content_layer.paste(avatar_resized, (int(cx), int(cy)), mask)
            draw.ellipse(
                (cx, cy, cx + avatar_size, cy + avatar_size),
                outline="#ffffff",
                width=2 * SCALE,
            )

        if pendant:
            p_size = int(avatar_size * 1.4)
            p_offset = int((p_size - avatar_size) / 2)
            p_resized = pendant.resize((p_size, p_size), Image.Resampling.LANCZOS)
            content_layer.paste(
                p_resized, (int(cx - p_offset), int(cy - p_offset)), p_resized
            )

        # Info text next to avatar
        info_x = cx + avatar_size + (12 * SCALE)  # Reduced gap 14 -> 12
        info_y = cy

        # QR Code Position (Reduced size: 75 -> 65)
        if qrcode:
            qr_size = 65 * SCALE
            # Align more to the right (remove the extra 5*SCALE margin)
            qr_x = cw + body_padding - qr_size
            qr_y = cy
            qr_resized = qrcode.resize((qr_size, qr_size))
            content_layer.paste(qr_resized, (int(qr_x), int(qr_y)))
            draw.rectangle(
                (qr_x, qr_y, qr_x + qr_size, qr_y + qr_size), outline="#eeeeee"
            )
            # Limit info width to avoid overlap with QR
            info_max_w = qr_x - info_x - (10 * SCALE)
        else:
            info_max_w = cw - (avatar_size + 14 * SCALE)

        # Name Line
        cursor_x = info_x
        cursor_y = info_y
        line_height = 30 * SCALE

        name = data.get("name", "AstrBot")
        name_w = draw.textlength(name, font=self.fonts["title"])
        draw.text((cursor_x, cursor_y), name, font=self.fonts["title"], fill=COLOR_PINK)
        cursor_x += name_w + (8 * SCALE)

        # Live Status Tag
        status = data.get("live_status")
        if status:
            tag_w = self._draw_tag(
                draw, cursor_x, cursor_y + (4 * SCALE), status, COLOR_BLUE, "#ffffff"
            )
            cursor_x += tag_w + (5 * SCALE)

        # UID Tag
        uid = data.get("uid")
        if uid:
            # Check overlap
            if (
                cursor_x + (70 * SCALE) > info_x + info_max_w
            ):  # approximate UID width check
                # Wrap to next line
                cursor_x = info_x
                cursor_y += line_height

            self._draw_tag(
                draw,
                cursor_x,
                cursor_y + (4 * SCALE),
                f"UID {uid}",
                (251, 114, 153, 25),
                "#fb7299",
                border="#fb7299",
            )

        # Move to Intro Position
        # Add gap after the name/tag block
        cursor_y += line_height + (5 * SCALE)

        # Intro
        intro = data.get("intro")
        if intro:
            # Measure and draw intro to handle height correctly
            draw.text(
                (info_x, cursor_y), intro, font=self.fonts["stats"], fill=COLOR_TEXT_SUB
            )
            bbox = draw.textbbox((info_x, cursor_y), intro, font=self.fonts["stats"])
            intro_h = bbox[3] - bbox[1]
            cursor_y += intro_h

        # Stats Grid
        stats_y = cursor_y + (15 * SCALE)  # Increased gap from 10 to 15
        stats = [
            ("人气", data.get("popularity")),
            ("时长", data.get("duration"))
            if data.get("duration")
            else ("开播", data.get("live_time")),
            ("分区", data.get("area_name")),
            ("累计观看", data.get("watched_show"))
            if data.get("watched_show")
            else ("点赞", data.get("likes"))
            if data.get("likes")
            else ("粉丝", data.get("fans")),
            ("增粉", data.get("fans_change")) if data.get("fans_change") else None,
        ]

        sx = info_x
        sy = stats_y
        for item in stats:
            if item is None:
                continue
            label, value = item
            if value is None:
                continue

            # Measure potential width to check overlap
            temp_w = self._get_stat_box_width(draw, label, str(value))

            # Check overlap with bounds
            if sx + temp_w > info_x + info_max_w + (qr_size if qrcode else 0):
                # If overflow, move to next row
                sx = info_x
                sy += 40 * SCALE

            actual_w = self._draw_stat_box(draw, sx, sy, label, str(value))
            sx += actual_w + (10 * SCALE)  # Dynamic gap

        # Title Line
        title = data.get("title")
        if title:
            # Adjusted gap: reduced to 45 * SCALE
            ty = sy + (45 * SCALE)
            tw = draw.textlength(title, font=self.fonts["subtitle"])
            box_h = 36 * SCALE
            box_w = tw + (28 * SCALE)

            draw.rectangle((info_x, ty, info_x + box_w, ty + box_h), fill="#fff0f5")
            draw.rectangle(
                (info_x, ty, info_x + (5 * SCALE), ty + box_h), fill=COLOR_PINK
            )
            draw.rounded_rectangle(
                (info_x, ty, info_x + box_w, ty + box_h), radius=6 * SCALE, outline=None
            )

            draw.text(
                (info_x + (14 * SCALE), ty + (5 * SCALE)),
                title,
                font=self.fonts["subtitle"],
                fill="#b85c76",
            )

            # Minimized bottom gap (2 * SCALE)
            final_y = ty + box_h + (2 * SCALE)
        else:
            final_y = sy + (45 * SCALE)

        y = final_y + body_padding

        return content_layer.crop((0, 0, width, int(y)))

    async def _render_dynamic_card(self, data: dict) -> str:
        # Download images
        banner_img = await self._get_image(data.get("banner"))
        avatar_img = await self._get_image(data.get("avatar"))
        pendant_img = await self._get_image(data.get("pendant"))
        qrcode_img = await self._get_image(data.get("qrcode"))

        # Content images
        content_images = []
        for url in data.get("image_urls", []):
            img = await self._get_image(url)
            if img:
                content_images.append(img)

        forward_images = []
        forward = data.get("forward", {})
        if forward:
            for url in forward.get("image_urls", []):
                img = await self._get_image(url)
                if img:
                    forward_images.append(img)

        # Canvas
        img = Image.new("RGBA", (CANVAS_WIDTH, 5000 * SCALE), (255, 255, 255, 255))
        draw = ImageDraw.Draw(img)

        y = 0

        # Banner
        if banner_img:
            aspect = banner_img.height / banner_img.width
            b_h = int(CANVAS_WIDTH * aspect)
            b_resized = banner_img.resize((CANVAS_WIDTH, b_h), Image.Resampling.LANCZOS)
            img.paste(b_resized, (0, y))
            y += b_h

        # Header Padding
        padding_x = 20 * SCALE
        y += 20 * SCALE

        # Avatar & Info (Reduced size: 54 -> 48)
        avatar_size = 48 * SCALE
        if avatar_img:
            mask = Image.new("L", (avatar_size, avatar_size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, avatar_size, avatar_size), fill=255)
            avatar_resized = avatar_img.resize(
                (avatar_size, avatar_size), Image.Resampling.LANCZOS
            )
            img.paste(avatar_resized, (int(padding_x), int(y)), mask)
            draw.ellipse(
                (padding_x, y, padding_x + avatar_size, y + avatar_size),
                outline="#eeeeee",
                width=2 * SCALE,
            )

        if pendant_img:
            p_size = int(avatar_size * 1.4)
            p_offset = int((p_size - avatar_size) / 2)
            p_resized = pendant_img.resize((p_size, p_size), Image.Resampling.LANCZOS)
            img.paste(
                p_resized, (int(padding_x - p_offset), int(y - p_offset)), p_resized
            )

        info_x = padding_x + avatar_size + (14 * SCALE)
        info_y = y

        name = data.get("name", "AstrBot")
        draw.text((info_x, info_y), name, font=self.fonts["title"], fill=COLOR_PINK)

        uid = data.get("uid")
        if uid:
            nw = draw.textlength(name, font=self.fonts["title"])
            self._draw_tag(
                draw,
                info_x + nw + (10 * SCALE),
                info_y + (6 * SCALE),
                f"UID {uid}",
                (251, 114, 153, 25),
                "#fb7299",
                border="#fb7299",
            )

        # Title Line
        title = data.get("title")
        if title:
            ty = info_y + (35 * SCALE)
            tw = draw.textlength(title, font=self.fonts["subtitle"])
            box_h = 36 * SCALE
            box_w = tw + (28 * SCALE)
            draw.rectangle((info_x, ty, info_x + box_w, ty + box_h), fill="#fff0f5")
            draw.rectangle(
                (info_x, ty, info_x + (5 * SCALE), ty + box_h), fill=COLOR_PINK
            )
            draw.text(
                (info_x + (14 * SCALE), ty + (5 * SCALE)),
                title,
                font=self.fonts["subtitle"],
                fill="#b85c76",
            )

        # QR Code (Reduced size: 60 -> 55)
        if qrcode_img:
            qr_size = 55 * SCALE
            qr_x = CANVAS_WIDTH - padding_x - qr_size
            qr_resized = qrcode_img.resize((qr_size, qr_size))
            img.paste(qr_resized, (int(qr_x), int(y)))
            draw.rectangle((qr_x, y, qr_x + qr_size, y + qr_size), outline="#eeeeee")

        y = max(
            y + avatar_size, info_y + (35 * SCALE) + ((36 * SCALE) if title else 0)
        ) + (20 * SCALE)

        # Text Body
        text_content = data.get("text", "")
        if text_content:
            y = await self._draw_rich_text_block(
                img,
                draw,
                padding_x,
                y,
                CANVAS_WIDTH - 2 * padding_x,
                text_content,
                self.fonts["body"],
            )
            y += 10 * SCALE

        # Gallery
        if content_images and not forward:
            y = self._draw_gallery(
                img, padding_x, y, CANVAS_WIDTH - 2 * padding_x, content_images
            )
            y += 10 * SCALE

        # Forward
        if forward:
            fwd_padding = 15 * SCALE
            fwd_x = padding_x
            fwd_w = CANVAS_WIDTH - 2 * padding_x

            # Create a separate image for forward content
            fwd_img = Image.new("RGBA", (fwd_w, 5000 * SCALE), (0, 0, 0, 0))
            fwd_draw = ImageDraw.Draw(fwd_img)

            fy_local = fwd_padding
            fwd_name = forward.get("name", "用户")
            fwd_avatar_url = forward.get("avatar")
            fwd_avatar = await self._get_image(fwd_avatar_url)

            fx_local = fwd_padding
            if fwd_avatar:
                f_sz = 28 * SCALE
                mask = Image.new("L", (f_sz, f_sz), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, f_sz, f_sz), fill=255)
                f_resized = fwd_avatar.resize((f_sz, f_sz), Image.Resampling.LANCZOS)
                fwd_img.paste(f_resized, (int(fx_local), int(fy_local)), mask)
                fx_local += f_sz + (8 * SCALE)

            fwd_draw.text(
                (fx_local, fy_local),
                f"@{fwd_name}",
                font=self.fonts["subtitle"],
                fill="#555555",
            )
            fy_local += 35 * SCALE

            fwd_title = forward.get("title")
            if fwd_title:
                fy_local = await self._draw_rich_text_block(
                    fwd_img,
                    fwd_draw,
                    fwd_padding,
                    fy_local,
                    fwd_w - 2 * fwd_padding,
                    fwd_title,
                    self.fonts["title"],
                    color="#222222",
                )
                fy_local += 5 * SCALE

            fwd_text = forward.get("text")
            if fwd_text:
                fy_local = await self._draw_rich_text_block(
                    fwd_img,
                    fwd_draw,
                    fwd_padding,
                    fy_local,
                    fwd_w - 2 * fwd_padding,
                    fwd_text,
                    self.fonts["body"],
                )
                fy_local += 5 * SCALE

            if forward_images:
                fy_local = self._draw_gallery(
                    fwd_img,
                    fwd_padding,
                    fy_local,
                    fwd_w - 2 * fwd_padding,
                    forward_images,
                )

            fy_local += fwd_padding

            draw.rounded_rectangle(
                (fwd_x, y, fwd_x + fwd_w, y + fy_local),
                radius=12 * SCALE,
                fill="#f7f8fa",
            )
            draw.rectangle(
                (fwd_x, y, fwd_x + (6 * SCALE), y + fy_local), fill=(251, 114, 153, 102)
            )

            img.paste(
                fwd_img.crop((0, 0, fwd_w, int(fy_local))),
                (int(fwd_x), int(y)),
                fwd_img.crop((0, 0, fwd_w, int(fy_local))),
            )

            y += fy_local

        y += 20 * SCALE
        return self._save_image(img.crop((0, 0, CANVAS_WIDTH, int(y))))

    async def _draw_rich_text_block(
        self, img_obj, draw_obj, x, y, width, text, font, color=COLOR_TEXT_MAIN
    ):
        lines = text.split("<br>")
        current_y = y
        line_height = font.getbbox("A")[3] + (6 * SCALE)

        for line in lines:
            if not line:
                current_y += line_height
                continue

            parts = re.split(r"(<img[^>]+>)", line)
            current_x = x

            for part in parts:
                if part.startswith("<img"):
                    m = re.search(r"src=['\"]([^'\"]+)['\"]", part)
                    if m:
                        src = m.group(1)
                        emoji = await self._get_image(src)
                        if emoji:
                            target_h = int(line_height * 0.9)
                            aspect = emoji.width / emoji.height
                            target_w = int(target_h * aspect)

                            if current_x + target_w > x + width:
                                current_x = x
                                current_y += line_height

                            emoji_resized = emoji.resize(
                                (target_w, target_h), Image.Resampling.LANCZOS
                            )
                            img_obj.paste(
                                emoji_resized,
                                (
                                    int(current_x),
                                    int(current_y + (line_height - target_h) / 2),
                                ),
                            )
                            current_x += target_w + (2 * SCALE)
                else:
                    sub_parts = re.split(r"(<a[^>]+>[^<]+</a>)", part)
                    for sub in sub_parts:
                        if sub.startswith("<a"):
                            m = re.search(r">([^<]+)<", sub)
                            link_text = m.group(1) if m else ""
                            w = draw_obj.textlength(link_text, font=font)
                            if current_x + w > x + width:
                                current_x = x
                                current_y += line_height

                            draw_obj.text(
                                (current_x, current_y),
                                link_text,
                                font=font,
                                fill=COLOR_BLUE,
                            )
                            current_x += w
                        else:
                            for char in sub:
                                cw = draw_obj.textlength(char, font=font)
                                if current_x + cw > x + width:
                                    current_x = x
                                    current_y += line_height
                                draw_obj.text(
                                    (current_x, current_y), char, font=font, fill=color
                                )
                                current_x += cw

            current_y += line_height

        return current_y

    def _draw_gallery(self, img_obj, x, y, width, images):
        if not images:
            return y

        # Original logic was vertical stack.
        # Images should be high quality.
        current_y = y
        for img in images:
            aspect = img.height / img.width
            target_h = int(width * aspect)

            # Max height check logic relative to width, maybe not needed if aspect is preserved

            img_resized = img.resize((width, target_h), Image.Resampling.LANCZOS)
            img_obj.paste(img_resized, (int(x), int(current_y)))
            current_y += target_h + (8 * SCALE)

        return current_y

    def _draw_tag(self, draw, x, y, text, bg_color, text_color, border=None):
        font = self.fonts["tag"]
        px = 6 * SCALE  # Reduced 8 -> 6
        py = 2 * SCALE

        left, top, right, bottom = font.getbbox(text)
        w = right - left
        h = bottom - top

        w += 2 * px
        h_box = h + 2 * py + (4 * SCALE)

        box = [x, y, x + w, y + h_box]

        draw.rounded_rectangle(box, radius=10 * SCALE, fill=bg_color, outline=border)
        draw.text((x + px, y + py), text, font=font, fill=text_color)

        return w  # Return width for layout calculation

    def _get_stat_box_width(self, draw, label, value):
        lw = draw.textlength(label, font=self.fonts["stats"])
        vw = draw.textlength(str(value), font=self.fonts["stats"])
        min_w = 45 * SCALE
        return max(min_w, max(lw, vw) + (16 * SCALE))

    def _draw_stat_box(self, draw, x, y, label, value):
        h = 36 * SCALE  # Reduced 40 -> 36
        w = self._get_stat_box_width(draw, label, value)

        box = [x, y, x + w, y + h]
        draw.rounded_rectangle(
            box, radius=6 * SCALE, outline=(251, 114, 153, 76), width=1 * SCALE
        )

        lw = draw.textlength(label, font=self.fonts["stats"])
        draw.text(
            (x + (w - lw) / 2, y + (3 * SCALE)),
            label,
            font=self.fonts["stats"],
            fill=COLOR_TEXT_SUB,
        )  # Reduced y offset 4 -> 3

        vw = draw.textlength(value, font=self.fonts["stats"])
        draw.text(
            (x + (w - vw) / 2, y + (18 * SCALE)),
            value,
            font=self.fonts["stats"],
            fill=COLOR_PINK,
        )  # Reduced y offset 20 -> 18

        return w

    def _draw_gradient_bg(self, img, w, h, start_color, end_color):
        base = Image.new("RGBA", (w, h), start_color)
        top = Image.new("RGBA", (w, h), end_color)
        mask = Image.linear_gradient("L")
        mask = mask.resize((w, h))
        base.paste(top, (0, 0), mask)
        img.paste(base, (0, 0))

    async def _get_image(self, url: str) -> Image.Image | None:
        if not url:
            return None
        if url.startswith("data:"):
            try:
                header, encoded = url.split(",", 1)
                data = base64.b64decode(encoded)
                return Image.open(io.BytesIO(data)).convert("RGBA")
            except Exception as e:
                logger.error(f"Failed to decode base64 image: {e}")
                return None
        return await download_image_as_pil(url)

    def _save_image(self, img: Image.Image) -> str:
        t = tempfile.mktemp(suffix=".jpg")
        if img.mode == "RGBA":
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])
            bg.save(t, quality=95)
        else:
            img.save(t, quality=95)
        return t

    # Interface methods for compatibility
    def reload_templates(self):
        pass  # No op

    async def build_render_data(
        self, item: dict, is_forward: bool = False
    ) -> dict[str, Any]:
        # Copied from original renderer.py to maintain logic
        render_data = await create_render_data()
        author_module = item.get("modules", {}).get("module_author") or {}
        render_data["name"] = author_module.get("name")
        render_data["avatar"] = author_module.get("face")
        render_data["pendant"] = (author_module.get("pendant") or {}).get("image")
        render_data["pub_ts"] = author_module.get("pub_ts")
        render_data["type"] = item.get("type")

        if item.get("type") == "DYNAMIC_TYPE_AV":
            archive = item["modules"]["module_dynamic"]["major"]["archive"]
            title = archive["title"]
            bv = archive["bvid"]
            cover_url = archive["cover"]
            try:
                content_text = item["modules"]["module_dynamic"]["desc"]["text"]
            except (TypeError, KeyError):
                content_text = None
            if content_text:
                rich_text = await parse_rich_text(
                    item["modules"]["module_dynamic"]["desc"],
                    item["modules"]["module_dynamic"]["topic"],
                )
                render_data["text"] = f"投稿了新视频<br>{rich_text}"
            else:
                render_data["text"] = "投稿了新视频<br>"
            render_data["title"] = title
            render_data["image_urls"] = [cover_url]
            if not is_forward:
                url = f"https://www.bilibili.com/video/{bv}"
                render_data["qrcode"] = await create_qrcode(url)
                render_data["url"] = url
            return render_data
        elif item.get("type") in (
            "DYNAMIC_TYPE_DRAW",
            "DYNAMIC_TYPE_WORD",
            "DYNAMIC_TYPE_ARTICLE",
        ):
            opus = item["modules"]["module_dynamic"]["major"]["opus"]
            summary = opus["summary"]
            jump_url = opus["jump_url"]
            topic = item["modules"]["module_dynamic"]["topic"]

            render_data["summary"] = summary["text"]
            render_data["text"] = await parse_rich_text(summary, topic)
            render_data["title"] = opus["title"]
            pics = opus.get("pics", [])
            render_data["image_urls"] = [pic["url"] for pic in pics[:9]]
            if not is_forward:
                url = f"https:{jump_url}"
                render_data["qrcode"] = await create_qrcode(url)
                render_data["url"] = url
            return render_data
        elif item.get("type") == "DYNAMIC_TYPE_FORWARD":
            try:
                content_text = item["modules"]["module_dynamic"]["desc"]["text"]
            except (TypeError, KeyError):
                content_text = None
            if content_text:
                rich_text = await parse_rich_text(
                    item["modules"]["module_dynamic"]["desc"],
                    item["modules"]["module_dynamic"]["topic"],
                )
                render_data["text"] = f"{rich_text}"
            return render_data

        return render_data
