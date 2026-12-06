import unittest
from unittest.mock import patch
from urllib.error import URLError
from get_control import cnc_deploy


class DurableCNCDeploymentTests(unittest.TestCase):
    def pending(self):
        return {'artifact_sha256':'a'*64,'cnc_job_id':'install-existing','retained_input':'/root/existing.tar.gz','retained_input_sha256':'b'*64}

    def test_busy_worker_is_polled_without_resubmitting_or_reading_credentials(self):
        host={'cnc_url':'http://10.0.0.1:8080','cnc_worker_id':'worker','pending_deployment':self.pending()}
        with patch.object(cnc_deploy,'request',return_value={'status':'running'}) as request:
            with self.assertRaises(cnc_deploy.DeploymentPending) as caught:
                cnc_deploy.send('worker',host,None,'a'*64)
            self.assertEqual(caught.exception.report['cnc_job_id'],'install-existing')
            request.assert_called_once_with(host['cnc_url'],'jobs/install-existing')

    def test_verification_job_id_is_persisted_and_reused_after_restart(self):
        pending=self.pending()
        install={'sha256':'a'*64,'cnc_baseline_preserved':True,'agent':{'ActiveState':'active'}}
        def first(origin,path,body=None):
            if path=='jobs/install-existing':return {'status':'completed'}
            if path=='jobs/install-existing/tasks':return [{'status':'completed','result':{'exit_code':0,'stdout':__import__('json').dumps(install)}}]
            if path=='jobs/targeted':return {'job_id':'verify-once'}
            self.fail(path)
        with patch.object(cnc_deploy,'request',side_effect=first):
            with self.assertRaises(cnc_deploy.DeploymentPending) as caught:
                cnc_deploy.finish_pending('http://10.0.0.1:8080','worker','a'*64,pending)
        saved=__import__('json').loads(__import__('json').dumps(caught.exception.report))
        self.assertEqual(saved['verification_job_id'],'verify-once')
        def second(origin,path,body=None):
            if path=='jobs/verify-once':return {'status':'completed'}
            if path=='jobs/verify-once/tasks':return [{'status':'completed','result':{'exit_code':0,'stdout':'{"sha256":"'+'b'*64+'"}'}}]
            self.fail('Restart resubmitted work: '+path)
        with patch.object(cnc_deploy,'request',side_effect=second):
            report=cnc_deploy.finish_pending('http://10.0.0.1:8080','worker','a'*64,saved)
        self.assertTrue(report['cnc_baseline_preserved'])
        self.assertEqual(report['verification_job_id'],'verify-once')

    def test_transient_poll_failure_keeps_the_existing_job_pending(self):
        host={'cnc_url':'http://10.0.0.1:8080','cnc_worker_id':'worker','pending_deployment':self.pending()}
        with patch.object(cnc_deploy,'request',side_effect=URLError('temporary')):
            with self.assertRaises(cnc_deploy.DeploymentPending):cnc_deploy.send('worker',host,None,'a'*64)

    def test_native_task_failure_is_terminal(self):
        with patch.object(cnc_deploy,'request',side_effect=[{'status':'failed'},[{'status':'failed'}]]):
            with self.assertRaisesRegex(RuntimeError,'CNC deployment job failed'):
                cnc_deploy.finish_pending('http://10.0.0.1:8080','worker','a'*64,self.pending())
