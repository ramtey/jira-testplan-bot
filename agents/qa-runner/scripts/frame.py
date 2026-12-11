import sys
from PIL import Image,ImageDraw,ImageFont
src,cap,dst=sys.argv[1:4]; W,H,TOP=1280,800,64
font=ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial.ttf",30)
im=Image.open(src).convert("RGB"); im.thumbnail((W-40,H-TOP-10))
c=Image.new("RGB",(W,H),(30,30,30)); c.paste(im,((W-im.width)//2,TOP))
d=ImageDraw.Draw(c); d.text(((W-d.textlength(cap,font=font))/2,16),cap,fill="white",font=font); c.save(dst)
