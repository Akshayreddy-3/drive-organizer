import unittest,sys,time
@unittest.skipUnless(sys.platform=="win32","Windows OCR")
class Speed(unittest.TestCase):
    def test_speed(self):
        import ai_pdf_renamer as r
        import tempfile,os
        with tempfile.TemporaryDirectory() as folder:
            path=os.path.join(folder,'sample.pdf')
            with r.fitz.open() as doc:
                for i in range(2):
                    p=doc.new_page(width=612,height=792)
                    p.insert_text((48,60),"Northwind Utilities",fontsize=18)
                    p.insert_text((48,96),"Fabrikam Holdings LLC",fontsize=11)
                    p.insert_text((48,113),"742 Evergreen Terrace, Suite 12",fontsize=10)
                    for k in range(38):
                        p.insert_text((48,158+15*k),f"Statement line {k+1} for your account. Please keep this page for your records.",fontsize=10)
                doc.save(path)
            pages=r.pdf_to_images(path)
            start=time.perf_counter()
            for p in pages:
                lines=r.windows_fast_ocr(p)
                print("OCR BENCH fast",round(time.perf_counter()-start,2),len(lines),lines[:3],flush=True)
                self.assertIn("Northwind Utilities", " ".join(lines))
                self.assertIn("Fabrikam Holdings LLC", " ".join(lines))
                self.assertIn("742 Evergreen Terrace", " ".join(lines))
