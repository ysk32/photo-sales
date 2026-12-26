from allauth.account.adapter import DefaultAccountAdapter


class OperatorAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request):
        """運営者はA15で作る。外からの登録は受け付けない。"""
        return False
