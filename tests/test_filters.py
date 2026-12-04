import unittest
from datetime import datetime,timezone
from crawler import salary_minimum,posting_age_hours,allowed_location,identify_source,classify_apply,evaluate

class Filters(unittest.TestCase):
    def test_salary(self):
        self.assertEqual(salary_minimum('CA$65K - CA$80K / year')[0],65000)
        self.assertEqual(salary_minimum('$32 - $40 an hour')[1],32)
        self.assertEqual(salary_minimum('Not disclosed')[2],'salary_missing')
        self.assertEqual(salary_minimum('$55K / year')[0],55000)
    def test_location(self):
        self.assertTrue(allowed_location('Burnaby, BC'))
        self.assertTrue(allowed_location('North Vancouver, BC'))
        self.assertFalse(allowed_location('Richmond, BC'))
        self.assertIsNone(allowed_location('Remote - Canada'))
    def test_age(self):
        self.assertEqual(posting_age_hours('3 days ago'),72)
        self.assertEqual(posting_age_hours('4 days ago'),96)
    def test_apply(self):
        self.assertEqual(classify_apply([{'title':'Apply on company site','link':'https://example.com/apply'}])[0],'Apply on Company Site')
    def test_eval(self):
        now=datetime(2026,12,4,tzinfo=timezone.utc)
        r=evaluate({'source':'Indeed','title':'Financial Analyst','company':'Test','location':'Vancouver BC','salary':'CAD 65000 / year','posted':'2 days ago','apply_method':'Apply on Company Site','apply_url':'https://company.example/jobs/1','job_url':'https://indeed.com/viewjob?jk=123'},now)
        self.assertEqual(r['status'],'ACCEPTED')
        r=evaluate({'source':'Glassdoor','title':'Trader','company':'Test','location':'Burnaby BC','salary':'$55K / year','posted':'4 days ago','apply_method':'Unknown'},now)
        self.assertEqual(r['status'],'REJECTED')
        r=evaluate({'source':'Indeed','title':'Data Scientist','location':'Vancouver BC','salary':'','posted':'today','apply_method':'Unknown'},now)
        self.assertEqual(r['status'],'REVIEW')
if __name__=='__main__': unittest.main()
